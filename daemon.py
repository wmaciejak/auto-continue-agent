#!/usr/bin/env python3
"""
Auto-Continue Daemon - Extended

Background service that automatically continues AI coding sessions
when rate limits are hit.

Supported tools:
- Codex CLI (OpenAI)
- OpenCode
- Claude Code (Anthropic)

Detection methods:
- Codex: Polls thread_history_1.sqlite for usageLimitExceeded errors
- OpenCode: Monitors log file for "usage limit exceeded" errors
- Claude: Scans session JSONL files for rate limit errors

Usage:
    python daemon.py                    # Run in foreground
    python daemon.py --log-level DEBUG  # Verbose logging
"""

import argparse
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Codex paths
CODEX_HOME = Path.home() / ".codex"
CODEX_THREAD_HISTORY_DB = CODEX_HOME / "thread_history_1.sqlite"
CODEX_STATE_DB = CODEX_HOME / "state_5.sqlite"

# OpenCode paths
OPENCODE_HOME = Path.home() / ".local" / "share" / "opencode"
OPENCODE_LOG_FILE = OPENCODE_HOME / "log" / "opencode.log"
OPENCODE_DB = OPENCODE_HOME / "opencode.db"

# Claude paths
CLAUDE_HOME = Path.home() / ".claude"
CLAUDE_PROJECTS_DIR = CLAUDE_HOME / "projects"

# State file (shared)
STATE_FILE = Path.home() / ".local" / "state" / "auto-continue-daemon.json"

DEFAULT_POLL_INTERVAL = 30  # seconds
DEFAULT_WAIT_MINUTES = 60
RESET_BUFFER = 60
RETRY_INTERVAL = 5 * 60
MAX_ATTEMPTS = 10
MAX_WAIT_SECONDS = 26 * 60 * 60  # 26 hours absolute max

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Message template sent when a Codex session is resumed
CODEX_CONTINUE_MESSAGE = (
    "Limit się zresetował. Kontynuuj poprzedne polecenie z tego miejsca, "
    "w którym przerwano. Nie powtarzaj już zrobionej pracy."
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logger = logging.getLogger("auto-continue-daemon")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format=LOG_FORMAT,
        datefmt=DATE_FORMAT,
    )


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------


def load_state() -> dict:
    """Load persisted state (tracks which sessions we've already continued)."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, IOError) as e:
            logger.warning(f"Failed to load state: {e}")
    return {"continued_sessions": {}}


def save_state(state: dict) -> None:
    """Persist state to disk."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE_FILE.parent, delete=False) as tmp:
        json.dump(state, tmp, indent=2)
    Path(tmp.name).replace(STATE_FILE)


# ---------------------------------------------------------------------------
# Time parsing
# ---------------------------------------------------------------------------


def parse_reset_time(time_str: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """
    Parse reset time strings into a datetime.
    Supports multiple formats:
    - '7:54 PM' (time only)
    - 'Nov 13th, 2026 11:28 PM' (full date)
    - '19:30' (24h format)
    """
    try:
        now = now or datetime.now()
        cleaned = time_str.strip()
        
        # Try full date formats first: "Nov 13th, 2026 11:28 PM"
        # Remove ordinal suffixes (st, nd, rd, th)
        cleaned_ordinal = re.sub(r'(\d+)(st|nd|rd|th)', r'\1', cleaned)
        
        for fmt in [
            "%B %d, %Y %I:%M %p",  # Nov 13, 2026 11:28 PM
            "%b %d, %Y %I:%M %p",  # Nov 13, 2026 11:28 PM (abbreviated)
        ]:
            try:
                parsed = datetime.strptime(cleaned_ordinal, fmt)
                return parsed
            except ValueError:
                continue
        
        # Try time-only formats
        for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
            try:
                parsed = datetime.strptime(cleaned, fmt)
                # Set to today
                candidate = now.replace(
                    hour=parsed.hour,
                    minute=parsed.minute,
                    second=0,
                    microsecond=0,
                )
                # A just-expired limit can still be reported during reset.
                if candidate < now - timedelta(seconds=RETRY_INTERVAL):
                    candidate += timedelta(days=1)
                return candidate
            except ValueError:
                continue
        
        return None
    except Exception as e:
        logger.warning(f"Failed to parse reset time '{time_str}': {e}")
        return None


# ---------------------------------------------------------------------------
# Codex detection
# ---------------------------------------------------------------------------


def get_codex_rate_limit_errors(max_age_seconds: int = 3600) -> list[dict]:
    """
    Query Codex thread_turns for recent usageLimitExceeded errors.
    Only returns errors from the last `max_age_seconds` seconds (default: 1 hour).
    Increased from 5 min to handle cases where daemon wasn't running.
    """
    if not CODEX_THREAD_HISTORY_DB.exists():
        return []

    now_sec = int(time.time())
    cutoff_sec = now_sec - max_age_seconds

    try:
        conn = sqlite3.connect(f"file:{CODEX_THREAD_HISTORY_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row

        rows = conn.execute("""
            SELECT 
                thread_id,
                turn_id,
                error_json,
                started_at,
                completed_at
            FROM thread_turns AS t
            WHERE error_json LIKE '%usageLimitExceeded%'
              AND status = 'failed'
              AND completed_at >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM thread_turns AS newer
                  WHERE newer.thread_id = t.thread_id
                    AND newer.rollout_ordinal > t.rollout_ordinal
              )
            ORDER BY started_at DESC
        """, (cutoff_sec,)).fetchall()

        results = []
        for row in rows:
            try:
                err = json.loads(row["error_json"])
                message = err.get("message", "")
                
                # Extract "try again at <time>" pattern - supports multiple formats
                # - "try again at 7:54 PM"
                # - "try again at Nov 13th, 2026 11:28 PM"
                reset_match = re.search(
                    r"try again at ((?:\w+ \d+(?:st|nd|rd|th)?,? \d+)?\s*\d{1,2}:\d{2}\s*(?:AM|PM)?)",
                    message,
                    re.IGNORECASE,
                )
                reset_time_str = reset_match.group(1) if reset_match else None

                results.append({
                    "thread_id": row["thread_id"],
                    "turn_id": row["turn_id"],
                    "error_message": message,
                    "reset_time_str": reset_time_str,
                    "started_at": row["started_at"],
                    "completed_at": row["completed_at"],
                })
            except (json.JSONDecodeError, KeyError) as e:
                logger.warning(f"Failed to parse Codex error_json for turn {row['turn_id']}: {e}")

        conn.close()
        return results

    except sqlite3.Error as e:
        logger.error(f"Codex database error: {e}")
        return []


def get_codex_thread_name(thread_id: str) -> str:
    """Get human-readable thread name from Codex state DB."""
    if not CODEX_STATE_DB.exists():
        return thread_id[:8]

    try:
        conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
        row = conn.execute(
            "SELECT name, title FROM threads WHERE id = ?",
            (thread_id,),
        ).fetchone()
        conn.close()
        
        if row:
            return row[0] or row[1] or thread_id[:8]
        return thread_id[:8]
    except sqlite3.Error:
        return thread_id[:8]


def resume_codex_session(thread_id: str) -> Optional[str]:
    """
    Resume a Codex session via the app-server WebSocket.

    Uses `codex_resume.start_turn()`:
    1. thread/resume — load thread history from disk
    2. turn/start — submit "continue" turn

    This works for threads in "failed" state (rate-limit exceeded),
    unlike `codex queue --resume`.
    """
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        from codex_resume import start_turn

        result = start_turn(thread_id, CODEX_CONTINUE_MESSAGE, timeout=120)
        turn_id = result["turn"]["id"]
        logger.info("Codex: submitted turn %s for %s", turn_id[:16], thread_id[:8])
        return turn_id
    except Exception as e:
        logger.error("Codex: resume failed: %s", e)
        return None


def latest_codex_turn(session_id: str) -> Optional[dict]:
    """Check for manual activity and asynchronous failures even after restart."""
    conn = sqlite3.connect(f"file:{CODEX_THREAD_HISTORY_DB}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("""
            SELECT turn_id, status, error_json, completed_at FROM thread_turns
            WHERE thread_id = ? ORDER BY rollout_ordinal DESC LIMIT 1
        """, (session_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# OpenCode detection
# ---------------------------------------------------------------------------


def get_opencode_rate_limit_errors(max_age_seconds: int = 3600) -> list[dict]:
    """
    Parse OpenCode log file for recent rate limit errors.
    Returns list of {session_id, error_message, reset_time_str, timestamp}.
    Increased from 5 min to handle cases where daemon wasn't running.
    """
    if not OPENCODE_LOG_FILE.exists():
        return []

    now_sec = int(time.time())
    cutoff_sec = now_sec - max_age_seconds
    cutoff_ms = cutoff_sec * 1000

    results = []

    try:
        # Read last 1000 lines (log can be large)
        with open(OPENCODE_LOG_FILE, "r") as f:
            lines = f.readlines()[-1000:]

        for line in lines:
            line = line.strip()
            if not line:
                continue

            # Parse structured log format:
            # timestamp=2026-11-07T16:12:09.833Z level=ERROR ... sessionID=ses_...
            if "usage limit exceeded" not in line.lower():
                continue

            # Extract timestamp
            ts_match = re.search(r"timestamp=(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z)", line)
            if not ts_match:
                continue

            ts_str = ts_match.group(1)
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                ts_sec = int(ts.timestamp())
            except ValueError:
                continue

            # Skip if too old
            if ts_sec < cutoff_sec:
                continue

            # Extract sessionID
            session_match = re.search(r"sessionID=(ses_\w+)", line)
            session_id = session_match.group(1) if session_match else "unknown"

            # Extract error message (if present)
            error_match = re.search(r'cause="([^"]+)"', line)
            error_message = error_match.group(1) if error_match else "usage limit exceeded"

            # Try to extract reset time (if mentioned)
            reset_match = re.search(r"try again (?:in|at) (\d+:\d+\s*(?:AM|PM)?)", error_message, re.IGNORECASE)
            reset_time_str = reset_match.group(1) if reset_match else None

            results.append({
                "session_id": session_id,
                "error_message": error_message,
                "reset_time_str": reset_time_str,
                "timestamp": ts_sec,
            })

        return results

    except IOError as e:
        logger.error(f"OpenCode log file error: {e}")
        return []


def get_opencode_session_name(session_id: str) -> str:
    """Get human-readable session name from OpenCode DB."""
    if not OPENCODE_DB.exists():
        return session_id[:12] if session_id != "unknown" else "unknown"

    try:
        conn = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True)
        row = conn.execute(
            "SELECT title FROM session_v2 WHERE id = ?",
            (session_id,),
        ).fetchone()
        conn.close()
        
        if row and row[0]:
            return row[0]
        return session_id[:12] if session_id != "unknown" else "unknown"
    except sqlite3.Error:
        return session_id[:12] if session_id != "unknown" else "unknown"


def resume_opencode_session(session_id: str) -> bool:
    """Resume an OpenCode session via CLI."""
    # OpenCode uses --continue or --session flag
    if session_id == "unknown":
        # Continue last session
        cmd = ["opencode", "--continue"]
    else:
        # Continue specific session
        cmd = ["opencode", "--session", session_id]

    logger.info(f"OpenCode: resuming session {session_id[:12]}...")
    
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "OPENCODE_NON_INTERACTIVE": "1"},
        )
        # OpenCode might exit immediately if non-interactive
        if result.returncode == 0:
            logger.info(f"OpenCode: resume command executed (exit {result.returncode})")
            return True
        else:
            logger.warning(f"OpenCode: resume exited with code {result.returncode}")
            return False
    except subprocess.TimeoutExpired:
        logger.warning("OpenCode: resume timed out")
        return False
    except FileNotFoundError:
        logger.error("'opencode' not found in PATH")
        return False


# ---------------------------------------------------------------------------
# Claude detection
# ---------------------------------------------------------------------------


def get_claude_rate_limit_errors(max_age_seconds: int = 3600) -> list[dict]:
    """
    Scan Claude session JSONL files for recent rate limit errors.
    Returns list of {session_id, project, error_message, reset_time, timestamp}.
    
    Claude error formats:
    - "Claude AI usage limit reached|1751911200" (Unix timestamp)
    - "You've hit your session limit · resets 3:45pm"
    - "You've hit your weekly limit · resets Mon 12:00am"
    
    Increased from 5 min to handle cases where daemon wasn't running.
    """
    if not CLAUDE_PROJECTS_DIR.exists():
        return []

    now_sec = int(time.time())
    cutoff_sec = now_sec - max_age_seconds
    results = []

    try:
        # Scan all project directories
        for project_dir in CLAUDE_PROJECTS_DIR.iterdir():
            if not project_dir.is_dir():
                continue

            # Find all session JSONL files
            for session_file in project_dir.glob("*.jsonl"):
                # Extract session ID from filename
                session_id = session_file.stem
                
                try:
                    # Get file modification time
                    mtime = int(session_file.stat().st_mtime)
                    if mtime < cutoff_sec:
                        continue  # Skip old files

                    # Read last 100 lines (session can be large)
                    with open(session_file, "r") as f:
                        lines = f.readlines()[-100:]

                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue

                        # Parse JSONL
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        # Check for rate limit errors
                        # Look in various fields where errors might appear
                        error_text = ""
                        if isinstance(entry, dict):
                            # Check common error fields
                            if "error" in entry:
                                error_text = str(entry["error"])
                            elif "message" in entry and isinstance(entry["message"], str):
                                error_text = entry["message"]
                            elif "content" in entry and isinstance(entry["content"], str):
                                error_text = entry["content"]
                        
                        # Check for rate limit patterns
                        if not any(pattern in error_text.lower() for pattern in [
                            "usage limit reached",
                            "usage limit",
                            "rate limit",
                            "hit your session limit",
                            "hit your weekly limit",
                        ]):
                            continue

                        # Extract reset time from error message
                        reset_time = None
                        reset_time_str = None

                        # Pattern 1: Unix timestamp "limit reached|1751911200"
                        ts_match = re.search(r"limit reached\|(\d+)", error_text)
                        if ts_match:
                            reset_timestamp = int(ts_match.group(1))
                            reset_time = reset_timestamp
                            reset_time_str = datetime.fromtimestamp(reset_timestamp).strftime("%H:%M")

                        # Pattern 2: "resets 3:45pm" or "resets Mon 12:00am"
                        if not reset_time:
                            time_match = re.search(
                                r"resets\s+(\w+)?\s*(\d{1,2}:\d{2}\s*(?:am|pm)?)",
                                error_text,
                                re.IGNORECASE,
                            )
                            if time_match:
                                day_part = time_match.group(1) or ""
                                time_part = time_match.group(2)
                                reset_time_str = f"{day_part} {time_part}".strip()
                                # Parse time for calculation
                                try:
                                    # Try parsing just the time
                                    for fmt in ["%I:%M%p", "%I:%M %p", "%H:%M"]:
                                        try:
                                            parsed = datetime.strptime(time_part.strip(), fmt)
                                            # Set to today
                                            now = datetime.now()
                                            candidate = now.replace(
                                                hour=parsed.hour,
                                                minute=parsed.minute,
                                                second=0,
                                                microsecond=0,
                                            )
                                            # If in past, assume tomorrow
                                            if candidate < now:
                                                candidate += timedelta(days=1)
                                            reset_time = int(candidate.timestamp())
                                            break
                                        except ValueError:
                                            continue
                                except Exception:
                                    pass

                        results.append({
                            "session_id": session_id,
                            "project": project_dir.name,
                            "error_message": error_text[:500],  # Truncate long messages
                            "reset_time": reset_time,
                            "reset_time_str": reset_time_str,
                            "timestamp": mtime,
                        })
                        break  # Only capture first error per session

                except Exception as e:
                    logger.debug(f"Error reading Claude session {session_file}: {e}")
                    continue

        return results

    except Exception as e:
        logger.error(f"Claude session scan error: {e}")
        return []


def get_claude_session_name(session_id: str) -> str:
    """Get a display name for a Claude session (uses project name as fallback)."""
    if not CLAUDE_PROJECTS_DIR.exists():
        return session_id[:12]

    # Scan projects to find which one contains this session
    for project_dir in CLAUDE_PROJECTS_DIR.iterdir():
        if not project_dir.is_dir():
            continue
        session_file = project_dir / f"{session_id}.jsonl"
        if session_file.exists():
            return f"{project_dir.name}/{session_id[:8]}"

    return session_id[:12]


def resume_claude_session(session_id: str) -> bool:
    """Resume a Claude session via CLI."""
    cmd = ["claude", "--resume", session_id]
    logger.info(f"Claude: resuming session {session_id[:12]}...")

    try:
        # Claude CLI is interactive, so we use a short timeout
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        # Claude might exit immediately or start interactive session
        if result.returncode == 0:
            logger.info(f"Claude: resume command executed (exit {result.returncode})")
            return True
        else:
            logger.warning(f"Claude: resume exited with code {result.returncode}")
            return False
    except subprocess.TimeoutExpired:
        logger.warning("Claude: resume timed out")
        return False
    except FileNotFoundError:
        logger.error("'claude' not found in PATH")
        return False


# ---------------------------------------------------------------------------
# Unified error handling
# ---------------------------------------------------------------------------


def first_attempt(error: dict, now: float) -> float:
    # Resolve time-only messages relative to the error, even if polling was delayed.
    occurred = error.get("completed_at") or error.get("timestamp") or now
    reset = parse_reset_time(error.get("reset_time_str") or "", datetime.fromtimestamp(occurred))
    deadline = reset.timestamp() if reset else None
    if deadline is None or deadline - now > MAX_WAIT_SECONDS:
        return now + DEFAULT_WAIT_MINUTES * 60
    if deadline <= occurred:
        return max(now, occurred + RETRY_INTERVAL)
    return max(now, deadline + RESET_BUFFER)


def schedule(state: dict, tool: str, error: dict) -> None:
    session = error["thread_id"] if tool == "codex" else error["session_id"]
    turn = error["turn_id"] if tool == "codex" else error["timestamp"]
    key = f"{tool}:{session}"
    pending = state.setdefault("pending", {})
    if key in pending or state["continued_sessions"].get(key, {}).get("turn_id") == turn:
        return
    now = time.time()
    due = first_attempt(error, now)
    pending[key] = dict(tool=tool, session_id=session, turn_id=turn,
                        resume_at=due, attempts=0, added_at=now)
    save_state(state)
    logger.info("%s: scheduled for %s", key[:20], datetime.fromtimestamp(due))


def finish(state: dict, key: str, outcome: str) -> None:
    job = state["pending"].pop(key)
    state["continued_sessions"][key] = {
        "tool": job["tool"], "session_id": job["session_id"], "turn_id": job["turn_id"],
        "continued_at": datetime.now().isoformat(), "outcome": outcome,
        "wait_seconds": int(time.time() - job["added_at"]),
    }
    save_state(state)
    logger.info("%s: %s", key[:20], outcome)


def process_job(state: dict, key: str) -> None:
    job = state["pending"][key]
    tool, session = job["tool"], job["session_id"]
    now = time.time()
    if now < job["resume_at"] and not job.get("submitted"):
        return

    if tool == "codex":
        latest = latest_codex_turn(session)
        if not latest:
            return finish(state, key, "thread missing")
        if latest["turn_id"] == job.get("submitted"):
            if latest["status"] == "inProgress" and now < job["resume_at"]:
                return
            if latest["status"] != "failed":
                return finish(state, key, "started")
            if "usageLimitExceeded" not in (latest["error_json"] or ""):
                return finish(state, key, "unrelated failure")
            job["turn_id"] = job.pop("submitted")
            job["resume_at"] = max(job["resume_at"], (latest["completed_at"] or now) + RETRY_INTERVAL)
            save_state(state)
            logger.warning("%s: still rate limited, retry scheduled", key[:20])
        elif latest["turn_id"] != job["turn_id"]:
            return finish(state, key, "superseded by newer turn")
        if now < job["resume_at"]:
            return

    if job["attempts"] >= MAX_ATTEMPTS:
        logger.error("%s: attempt limit reached", key[:20])
        return finish(state, key, "exhausted")

    # Persist before dispatch so a restart cannot immediately repeat the request.
    job["attempts"] += 1
    job["resume_at"] = now + RETRY_INTERVAL
    save_state(state)
    if tool == "codex":
        job["submitted"] = resume_codex_session(session)
        success = bool(job["submitted"])
    else:
        resume = resume_claude_session if tool == "claude" else resume_opencode_session
        success = resume(session)
        if success:
            return finish(state, key, "started")
    job["resume_at"] = time.time() + RETRY_INTERVAL
    save_state(state)
    if not success:
        if job["attempts"] >= MAX_ATTEMPTS:
            return finish(state, key, "exhausted")
        logger.warning("%s: attempt %d failed, retry in 5 minutes", key[:20], job["attempts"])


def poll() -> None:
    state = load_state()
    for tool, detect in (("codex", get_codex_rate_limit_errors),
                         ("opencode", get_opencode_rate_limit_errors),
                         ("claude", get_claude_rate_limit_errors)):
        seen = set()
        for error in sorted(detect(), key=lambda e: e.get("timestamp", 0), reverse=True):
            session = error.get("thread_id") or error.get("session_id")
            if session not in seen:
                schedule(state, tool, error)
                seen.add(session)
    for key in list(state.get("pending", {})):
        try:
            process_job(state, key)
        except Exception:
            logger.exception("%s: failed to process pending resume", key[:20])


def main_loop(poll_interval: int) -> None:
    logger.info("Starting auto-continue daemon (poll every %ds, retry every %ds)",
                poll_interval, RETRY_INTERVAL)
    while True:
        try:
            poll()
        except Exception:
            logger.exception("Unexpected error in main loop")
        time.sleep(poll_interval)


# ---------------------------------------------------------------------------
# Signal handlers
# ---------------------------------------------------------------------------


def handle_signal(signum: int, frame) -> None:
    logger.info(f"Received signal {signum}, shutting down...")
    sys.exit(0)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Auto-continue daemon for Codex, OpenCode, and Claude",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=DEFAULT_POLL_INTERVAL,
        help=f"Seconds between checks (default: {DEFAULT_POLL_INTERVAL})",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level (default: INFO)",
    )
    args = parser.parse_args()

    setup_logging(args.log_level)

    # Install signal handlers
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # Check prerequisites
    if not CODEX_THREAD_HISTORY_DB.exists() and not OPENCODE_LOG_FILE.exists() and not CLAUDE_PROJECTS_DIR.exists():
        logger.error("None of the supported tools found (Codex, OpenCode, or Claude)")
        logger.error(f"  Codex: {CODEX_THREAD_HISTORY_DB}")
        logger.error(f"  OpenCode: {OPENCODE_LOG_FILE}")
        logger.error(f"  Claude: {CLAUDE_PROJECTS_DIR}")
        return 1

    try:
        main_loop(args.poll_interval)
        return 0
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
