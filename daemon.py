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
CODEX_PENDING_FILE = Path.home() / ".local" / "state" / "codex-auto-continue-pending.json"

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
MAX_CONSECUTIVE_WAITS = 10  # safety limit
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
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2))
    except IOError as e:
        logger.error(f"Failed to save state: {e}")


def mark_continued(tool: str, session_id: str, turn_id: str, wait_seconds: int) -> None:
    """Mark a session/turn as handled."""
    state = load_state()
    key = f"{tool}:{session_id}"
    state["continued_sessions"][key] = {
        "tool": tool,
        "session_id": session_id,
        "turn_id": turn_id,
        "continued_at": datetime.now().isoformat(),
        "wait_seconds": wait_seconds,
    }
    save_state(state)


def already_continued(tool: str, session_id: str, turn_id: str) -> bool:
    """Check if we've already handled this specific turn."""
    state = load_state()
    key = f"{tool}:{session_id}"
    entry = state["continued_sessions"].get(key)
    if not entry:
        return False
    return entry.get("turn_id") == turn_id


# ---------------------------------------------------------------------------
# Time parsing
# ---------------------------------------------------------------------------


def parse_reset_time(time_str: str) -> Optional[datetime]:
    """
    Parse reset time strings into a datetime.
    Supports multiple formats:
    - '7:54 PM' (time only)
    - 'Nov 13th, 2026 11:28 PM' (full date)
    - '19:30' (24h format)
    """
    try:
        now = datetime.now()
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
        for fmt in ("%I:%M %p", "%H:%M"):
            try:
                parsed = datetime.strptime(cleaned, fmt)
                # Set to today
                candidate = now.replace(
                    hour=parsed.hour,
                    minute=parsed.minute,
                    second=0,
                    microsecond=0,
                )
                # If it's in the past, assume tomorrow
                if candidate < now:
                    candidate += timedelta(days=1)
                return candidate
            except ValueError:
                continue
        
        return None
    except Exception as e:
        logger.warning(f"Failed to parse reset time '{time_str}': {e}")
        return None


def seconds_until(target: datetime) -> int:
    """Seconds until target datetime."""
    delta = (target - datetime.now()).total_seconds()
    return max(0, int(delta))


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
            FROM thread_turns
            WHERE error_json LIKE '%usageLimitExceeded%'
              AND status = 'failed'
              AND completed_at >= ?
            ORDER BY started_at DESC
            LIMIT 20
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


def resume_codex_session(thread_id: str) -> bool:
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
        turn_id = result.get("turn", {}).get("id", "?")
        logger.info(f"Codex: turn started: turn_id={turn_id[:16]}, thread={thread_id[:8]}...")
        return True
    except Exception as e:
        logger.error(f"Codex: resume failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Pending resumes (survive daemon restarts)
# ---------------------------------------------------------------------------


def load_pending_resumes() -> list[dict]:
    """Load persisted pending resume entries."""
    if not CODEX_PENDING_FILE.exists():
        return []
    try:
        return json.loads(CODEX_PENDING_FILE.read_text())
    except (json.JSONDecodeError, IOError) as e:
        logger.warning(f"Failed to load pending resumes: {e}")
        return []


def save_pending_resumes(pending: list[dict]) -> None:
    try:
        CODEX_PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        CODEX_PENDING_FILE.write_text(json.dumps(pending, indent=2))
    except IOError as e:
        logger.error(f"Failed to save pending resumes: {e}")


def add_pending_resume(session_id: str, reset_at: float) -> None:
    """Add or update a pending resume entry."""
    pending = load_pending_resumes()
    pending = [p for p in pending if p["session_id"] != session_id]
    pending.append({
        "session_id": session_id,
        "resume_at": reset_at,
        "added_at": datetime.now().isoformat(),
    })
    save_pending_resumes(pending)


def remove_pending_resume(session_id: str) -> None:
    pending = load_pending_resumes()
    pending = [p for p in pending if p["session_id"] != session_id]
    save_pending_resumes(pending)


def process_pending_resumes() -> list[dict]:
    """Check pending resumes — return ones that are ready."""
    now = time.time()
    ready = []
    for p in load_pending_resumes():
        if p.get("resume_at", 0) <= now:
            ready.append(p)
            remove_pending_resume(p["session_id"])
    return ready


def get_reset_at_from_api() -> Optional[float]:
    """Query Codex app-server for the current primary window reset timestamp."""
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        from codex_resume import get_primary_reset_at
        return get_primary_reset_at()
    except Exception as e:
        logger.debug(f"Could not query reset_at from app-server: {e}")
        return None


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
        # Run in background (don't wait for interactive session)
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "OPENCODE_NON_INTERACTIVE": "1"},
        )
        # OpenCode might exit immediately if non-interactive
        if result.returncode == 0 or result.returncode == 1:
            logger.info(f"OpenCode: resume command executed (exit {result.returncode})")
            return True
        else:
            logger.warning(f"OpenCode: resume exited with code {result.returncode}")
            return False
    except subprocess.TimeoutExpired:
        # Timeout is expected if OpenCode starts interactive session
        logger.info("OpenCode: resume command started (interactive session)")
        return True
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
        # If it starts successfully, we consider it a success
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        # Claude might exit immediately or start interactive session
        if result.returncode in [0, 1, 124]:  # 124 = timeout
            logger.info(f"Claude: resume command executed (exit {result.returncode})")
            return True
        else:
            logger.warning(f"Claude: resume exited with code {result.returncode}")
            return False
    except subprocess.TimeoutExpired:
        # Timeout is expected - Claude starts interactive session
        logger.info("Claude: resume command started (interactive session)")
        return True
    except FileNotFoundError:
        logger.error("'claude' not found in PATH")
        return False


# ---------------------------------------------------------------------------
# Unified error handling
# ---------------------------------------------------------------------------


def handle_rate_limit_error(tool: str, error: dict) -> bool:
    """
    Process a single rate limit error from any tool.
    Returns True if we successfully resumed the session.
    """
    if tool == "codex":
        session_id = error["thread_id"]
        turn_id = error["turn_id"]
        session_name = get_codex_thread_name(session_id)
        resume_fn = resume_codex_session
    elif tool == "opencode":
        session_id = error["session_id"]
        turn_id = error.get("timestamp", "unknown")
        session_name = get_opencode_session_name(session_id)
        resume_fn = resume_opencode_session
    elif tool == "claude":
        session_id = error["session_id"]
        turn_id = str(error.get("timestamp", "unknown"))
        session_name = get_claude_session_name(session_id)
        resume_fn = resume_claude_session
    else:
        logger.error(f"Unknown tool: {tool}")
        return False

    reset_time_str = error.get("reset_time_str")

    # Check if we've already handled this turn
    if already_continued(tool, session_id, turn_id):
        logger.debug(f"Already handled {tool} turn {turn_id} for session {session_id[:12]}")
        return False

    logger.info(f"{tool.capitalize()}: rate limit detected in session '{session_name}' ({session_id[:12]}...)")

    # Calculate wait time
    if reset_time_str:
        reset_time = parse_reset_time(reset_time_str)
        if reset_time:
            wait_seconds = seconds_until(reset_time)
            if wait_seconds > MAX_WAIT_SECONDS:
                logger.warning(
                    f"Calculated wait ({wait_seconds}s) exceeds max ({MAX_WAIT_SECONDS}s). "
                    f"Reset time '{reset_time_str}' may be stale. Using default."
                )
                wait_seconds = DEFAULT_WAIT_MINUTES * 60
            else:
                logger.info(
                    f"Reset time: {reset_time_str} ({reset_time.strftime('%H:%M:%S')}). "
                    f"Waiting {wait_seconds}s ({wait_seconds // 60}m{wait_seconds % 60}s)"
                )
        else:
            wait_seconds = DEFAULT_WAIT_MINUTES * 60
            logger.info(f"Could not parse reset time '{reset_time_str}', using default {DEFAULT_WAIT_MINUTES}m")
    else:
        wait_seconds = DEFAULT_WAIT_MINUTES * 60
        logger.info(f"No reset time in error, using default {DEFAULT_WAIT_MINUTES}m")

    # Wait
    if wait_seconds > 0:
        logger.info(f"Sleeping for {wait_seconds}s...")
        time.sleep(wait_seconds)

    # Resume session
    success = resume_fn(session_id)
    
    if success:
        mark_continued(tool, session_id, turn_id, wait_seconds)
        logger.info(f"{tool.capitalize()}: auto-continue completed for session '{session_name}'")
    else:
        logger.error(f"{tool.capitalize()}: FAILED to resume session '{session_name}' ({session_id[:12]}...)")
        logger.error(f"{tool.capitalize()}: Manual intervention may be required - please resume session manually")
    
    return success


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main_loop(poll_interval: int) -> None:
    """Main daemon loop."""
    logger.info(f"Starting auto-continue daemon (poll every {poll_interval}s)")
    logger.info(f"Monitoring Codex: {CODEX_THREAD_HISTORY_DB}")
    logger.info(f"Monitoring OpenCode: {OPENCODE_LOG_FILE}")
    logger.info(f"Monitoring Claude: {CLAUDE_PROJECTS_DIR}")
    logger.info(f"State file: {STATE_FILE}")
    logger.info(f"Pending resumes file: {CODEX_PENDING_FILE}")

    consecutive_waits = 0

    while True:
        try:
            # Process pending resumes from previous sessions (e.g., after restart)
            for ready in process_pending_resumes():
                logger.info(f"Codex: processing pending resume: {ready['session_id'][:8]}...")
                if resume_codex_session(ready["session_id"]):
                    mark_continued("codex", ready["session_id"], "pending-resume", 3600)

            # Check Codex
            codex_errors = get_codex_rate_limit_errors()
            if codex_errors:
                latest = codex_errors[0]
                success = handle_rate_limit_error("codex", latest)
                if success:
                    consecutive_waits += 1
                    if consecutive_waits >= MAX_CONSECUTIVE_WAITS:
                        logger.warning(
                            f"Hit {MAX_CONSECUTIVE_WAITS} consecutive waits. "
                            f"Pausing for 10 minutes to avoid infinite loop."
                        )
                        time.sleep(600)
                        consecutive_waits = 0
                    continue

            # Check OpenCode
            opencode_errors = get_opencode_rate_limit_errors()
            if opencode_errors:
                latest = opencode_errors[0]
                success = handle_rate_limit_error("opencode", latest)
                if success:
                    consecutive_waits += 1
                    if consecutive_waits >= MAX_CONSECUTIVE_WAITS:
                        logger.warning(
                            f"Hit {MAX_CONSECUTIVE_WAITS} consecutive waits. "
                            f"Pausing for 10 minutes to avoid infinite loop."
                        )
                        time.sleep(600)
                        consecutive_waits = 0
                    continue

            # Check Claude
            claude_errors = get_claude_rate_limit_errors()
            if claude_errors:
                latest = claude_errors[0]
                success = handle_rate_limit_error("claude", latest)
                if success:
                    consecutive_waits += 1
                    if consecutive_waits >= MAX_CONSECUTIVE_WAITS:
                        logger.warning(
                            f"Hit {MAX_CONSECUTIVE_WAITS} consecutive waits. "
                            f"Pausing for 10 minutes to avoid infinite loop."
                        )
                        time.sleep(600)
                        consecutive_waits = 0
                    continue

            # No errors found
            logger.debug("No rate limit errors detected")
            consecutive_waits = 0
            time.sleep(poll_interval)

        except KeyboardInterrupt:
            logger.info("Interrupted, shutting down...")
            break
        except Exception as e:
            logger.exception(f"Unexpected error in main loop: {e}")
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
