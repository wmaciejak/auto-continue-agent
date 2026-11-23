#!/usr/bin/env python3
"""
Codex Resume via App-Server WebSocket.

Sends a turn (message) to a Codex thread through the local app-server
WebSocket, or resumes a thread. This is the working method that replaced
`codex queue --resume` — because `codex queue` fails for threads that are
"failed" (after rate limits), while the app-server WebSocket can resume
a thread and start a turn.

Usage:
    from codex_resume import AppServerClient, resume_turn, get_rate_limits

    # Resume and start a turn:
    resume_turn("01a1fd4b-dea0-7b60-9bcc-04afd57ee951", "Continue: ...message...")

Environment:
    CODEX_APP_SERVER_SOCK: path to app-server control socket
        (default: ~/.codex/app-server-control/app-server-control.sock,
         or the actual socket found under /tmp/codex-daemon-*/)
"""

import base64
import glob
import json
import os
import socket
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

LOG_PREFIX = "codex-resume"


def find_control_socket() -> Optional[str]:
    """
    Find the Codex app-server control socket path.

    Prefers the symlink in ~/.codex/app-server-control/, falls back to
    scanning /tmp/codex-daemon-*/ for the socket of the live daemon.
    """
    symlink = Path.home() / ".codex" / "app-server-control" / "app-server-control.sock"
    if symlink.exists() and symlink.is_symlink():
        # Resolve the symlink
        target = Path(os.readlink(symlink))
        if target.exists():
            return str(target)

    # Fallback: scan /tmp/codex-daemon-* directories
    candidates = sorted(glob.glob("/tmp/codex-daemon-*/[a-f0-9-]*.sock"), key=os.path.getmtime)
    for c in reversed(candidates):
        # Skip .lock files
        if c.endswith(".lock"):
            continue
        # Check if there's a live process listening (try connect)
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(c)
            s.close()
            return c
        except OSError:
            continue

    return None


class AppServerClient:
    """Minimal JSON-RPC over WebSocket client to the Codex app-server."""

    def __init__(self, sock_path: Optional[str] = None):
        self.sock_path = sock_path or os.environ.get("CODEX_APP_SERVER_SOCK") or find_control_socket()
        if not self.sock_path:
            raise RuntimeError("No Codex app-server control socket found")
        self._next_id = 1

    # ------------------------------------------------------------------
    # WebSocket plumbing
    # ------------------------------------------------------------------

    def _ws_connect(self) -> socket.socket:
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(15)
        s.connect(self.sock_path)
        s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("app-server closed during websocket handshake")
            buf += chunk
        # Validate 101
        if b"101" not in buf.split(b"\r\n")[0]:
            raise ConnectionError(f"websocket handshake failed: {buf[:200]!r}")
        return s

    def _ws_send_text(self, s: socket.socket, text: str) -> None:
        data = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        ln = len(data)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        s.sendall(bytes(header) + masked)

    def _ws_recv_frame(self, s: socket.socket) -> tuple[int, bytes]:
        hdr = b""
        while len(hdr) < 2:
            hdr += s.recv(2 - len(hdr))
        opcode = hdr[0] & 0x0F
        ln = hdr[1] & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", s.recv(2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", s.recv(8))[0]
        data = b""
        while len(data) < ln:
            data += s.recv(ln - len(data))
        return opcode, data

    def _ws_recv_until_id(self, s: socket.socket, id: int, timeout: float) -> dict:
        """Receive frames until a frame with this id arrives."""
        deadline = time.time() + timeout
        last_msg = None
        while time.time() < deadline:
            s.settimeout(max(0.1, deadline - time.time()))
            try:
                op, data = self._ws_recv_frame(s)
            except socket.timeout:
                break
            if op != 1:
                continue
            msg = json.loads(data.decode())
            last_msg = msg
            if msg.get("id") == id:
                return msg
        raise TimeoutError(f"timed out waiting for rpc id={id}, last={last_msg}")

    # ------------------------------------------------------------------
    # JSON-RPC
    # ------------------------------------------------------------------

    def rpc(self, method: str, params: dict, timeout: float = 30.0) -> dict:
        """Send an RPC call and wait for the response."""
        id = self._next_id
        self._next_id += 1
        s = self._ws_connect()
        try:
            # initialize
            init = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "auto-continue-agent", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            }
            self._ws_send_text(s, json.dumps(init))
            self._ws_recv_until_id(s, 1, timeout=5)

            self._ws_send_text(s, json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            return self._ws_recv_until_id(s, id, timeout=timeout)
        finally:
            s.close()


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def get_rate_limits(client: AppServerClient) -> dict:
    """Return account/rateLimits/read result — contains primary.resetsAt."""
    resp = client.rpc("account/rateLimits/read", {}, timeout=10)
    if "error" in resp:
        raise RuntimeError(f"account/rateLimits/read error: {resp['error']}")
    return resp["result"]


def get_primary_reset_at() -> Optional[int]:
    """Get the primary (hourly) window reset timestamp, or None."""
    client = AppServerClient()
    limits = get_rate_limits(client)
    return limits.get("rateLimits", {}).get("primary", {}).get("resetsAt")


def resume_thread(thread_id: str, exclude_turns: bool = True) -> dict:
    """Resume a thread without starting a turn."""
    client = AppServerClient()
    return client.rpc("thread/resume", {"threadId": thread_id, "excludeTurns": exclude_turns}, timeout=30)


def start_turn(thread_id: str, text: str, timeout: float = 90.0) -> dict:
    """
    Resume thread and start a turn. Returns immediately after the turn starts.

    Note: `turn/start` returns as soon as the turn is submitted (status=inProgress).
    It does NOT wait for the model to finish.
    """
    client = AppServerClient()
    resume = client.rpc("thread/resume", {"threadId": thread_id}, timeout=30)
    if "error" in resume:
        raise RuntimeError(f"thread/resume error: {resume['error']}")
    start = client.rpc("turn/start", {
        "threadId": thread_id,
        "input": [{"type": "text", "text": text}],
    }, timeout=timeout)
    if "error" in start:
        raise RuntimeError(f"turn/start error: {start['error']}")
    return start["result"]


def resume_turn(thread_id: str, text: str) -> dict:
    """Start a turn on a thread — alias of start_turn."""
    return start_turn(thread_id, text)


def get_rate_limit_state() -> dict:
    """Quick check of rate limit state."""
    client = AppServerClient()
    limits = get_rate_limits(client)
    primary = limits.get("rateLimits", {}).get("primary") or {}
    return {
        "ordinary_usage_allowed": limits.get("ordinaryUsageAllowed"),
        "primary": primary,
        "reached_type": limits.get("rateLimits", {}).get("rateLimitReachedType"),
    }


if __name__ == "__main__":
    # Self-test / demo: show rate limits and try resume of the last session
    from pathlib import Path

    state = get_rate_limit_state()
    print(json.dumps(state, indent=2))

    idx = Path.home() / ".codex" / "session_index.jsonl"
    if idx.exists():
        last = idx.read_text().strip().splitlines()[-1]
        session = json.loads(last)
        print(f"\nLast session: {session['id']} — {session['thread_name']}")
        print(resume_thread(session["id"]))
