import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import daemon


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.reset = datetime(2026, 12, 22, 23, 52).timestamp()
        self.now = self.reset - 3724.5
        for name, value in {
            "STATE_FILE": root / "state.json",
            "CODEX_THREAD_HISTORY_DB": root / "history.sqlite",
            "OPENCODE_LOG_FILE": root / "missing.log",
            "CLAUDE_PROJECTS_DIR": root / "missing",
        }.items():
            self.mock(name, new=value)
        self.mock("time.time", side_effect=lambda: self.now)
        self.resume = self.mock("resume_codex_session", return_value="second")
        self.db = sqlite3.connect(daemon.CODEX_THREAD_HISTORY_DB)
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE thread_turns (
            thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER PRIMARY KEY,
            status TEXT, error_json TEXT, started_at INTEGER, completed_at INTEGER)""")
        self.turn("first")

    def mock(self, name, **kwargs):
        m = patch("daemon." + name, **kwargs)
        self.addCleanup(m.stop)
        return m.start()

    def turn(self, turn, status="failed", session="abc"):
        error = json.dumps({"message": "try again at 11:52 PM", "code": "usageLimitExceeded"})
        self.db.execute("INSERT INTO thread_turns VALUES (?, ?, NULL, ?, ?, ?, ?)",
                        (session, turn, status, error if status == "failed" else None,
                         int(self.now), int(self.now)))
        self.db.commit()

    def tick(self, offset):
        self.now = self.reset + offset
        daemon.poll()
        return daemon.load_state()["pending"]

    def test_december_22_and_retry_after_async_limit(self):
        daemon.poll()
        self.tick(-0.5)
        self.tick(59)
        self.resume.assert_not_called()
        self.tick(60)
        self.resume.assert_called_once_with("abc")
        self.now += 3
        self.turn("second")
        self.assertEqual(self.tick(90)["codex:abc"]["resume_at"], self.reset + 363)
        self.tick(362)
        self.assertEqual(self.resume.call_count, 1)
        self.resume.return_value = "third"
        self.tick(363)
        self.turn("third", "completed")
        self.assertEqual(self.tick(390), {})
        self.tick(800)
        self.assertEqual(self.resume.call_count, 2)

    def test_failed_rpc_survives_reload_and_stops(self):
        self.mock("MAX_ATTEMPTS", new=2)
        self.resume.return_value = None
        daemon.poll()
        self.tick(60)
        self.tick(359)
        self.assertEqual(self.resume.call_count, 1)
        self.assertEqual(self.tick(360), {})
        self.tick(700)
        self.assertEqual(self.resume.call_count, 2)

    def test_manual_resume_and_parallel_thread(self):
        self.turn("other", session="xyz")
        daemon.poll()
        self.turn("manual", "inProgress")
        self.tick(60)
        self.resume.assert_called_once_with("xyz")

    def test_unconfirmed_start_retries_after_five_minutes(self):
        daemon.poll()
        self.tick(60)
        self.tick(359)
        self.assertEqual(self.resume.call_count, 1)
        self.tick(360)
        self.assertEqual(self.resume.call_count, 2)

    def test_just_expired_reset(self):
        self.now = self.reset + 2
        self.turn("second")
        self.assertEqual(self.tick(29)["codex:abc"]["resume_at"], self.reset + 302)

    def test_midnight_and_full_date(self):
        for value in ("12:05 AM", "Dec 23rd, 2026 12:05 AM"):
            self.assertEqual(daemon.first_attempt({"reset_time_str": value}, self.reset),
                             self.reset + 14 * 60)

    def test_cli_errors(self):
        run = self.mock("subprocess.run")
        run.return_value.returncode = 1
        self.assertFalse(daemon.resume_claude_session("abc"))
        run.side_effect = daemon.subprocess.TimeoutExpired("opencode", 10)
        self.assertFalse(daemon.resume_opencode_session("abc"))
