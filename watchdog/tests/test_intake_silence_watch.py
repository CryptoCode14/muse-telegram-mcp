"""Test the intake-silence-watch P1 extension (Issue 5/10).

Covers the daemon-silence check (fresh/stale/pending/inactive/missing),
the NATS fallback marker (young/old/absent), and the dry-run alert path.
No NATS connection, no systemd, no sends - the nats module is stubbed.
Run from the repo root:
    python3 watchdog/tests/test_intake_silence_watch.py
"""
import json
import os
import sys
import tempfile
import time
import types
import unittest

WATCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'intake-silence-watch.py')

sys.modules['nats'] = types.ModuleType('nats')

import importlib.util
spec = importlib.util.spec_from_file_location('intake_silence_watch', WATCH)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class FakeProc:
    def __init__(self, rc):
        self.returncode = rc


class TestDaemonCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = time.time()
        self.orig_run = w.subprocess.run
        w.subprocess.run = lambda *a, **k: FakeProc(0)
        self.status = os.path.join(self.tmp, "status.json")
        w.DAEMONS = {"testbot": ("telegram-daemon@testbot", self.status)}

    def tearDown(self):
        w.subprocess.run = self.orig_run

    def _write(self, **kw):
        d = {"ts": self.now, "last_poll_at": self.now - 20,
             "last_poll_ok": True, "pending_updates": 0}
        d.update(kw)
        json.dump(d, open(self.status, "w"))

    def test_fresh_active_clean(self):
        self._write()
        self.assertEqual(w.check_daemon("testbot", self.now), [])

    def test_stale_poll_flagged(self):
        self._write(last_poll_at=self.now - 400)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("400s old" in r for r in reasons), reasons)

    def test_unset_poll_fresh_status_clean(self):
        # Daemon just (re)started: last_poll_at=0 until first poll.
        # Must not report the raw epoch as the age (2026-12-15 bug).
        self._write(last_poll_at=0)
        self.assertEqual(w.check_daemon("testbot", self.now), [])

    def test_unset_poll_stale_status_flagged_with_real_age(self):
        self._write(last_poll_at=0, ts=self.now - 400)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("not polled yet" in r and "400s" in r
                            for r in reasons), reasons)

    def test_poll_ok_false_flagged(self):
        self._write(last_poll_ok=False)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("last_poll_ok" in r for r in reasons), reasons)

    def test_pending_flagged(self):
        self._write(pending_updates=3)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("pending_updates=3" in r for r in reasons), reasons)

    def test_inactive_flagged(self):
        w.subprocess.run = lambda *a, **k: FakeProc(3)
        self._write()
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("not active" in r for r in reasons), reasons)

    def test_missing_file_flagged(self):
        w.DAEMONS = {"testbot": ("telegram-daemon@testbot",
                                 os.path.join(self.tmp, "nope.json"))}
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("unreadable" in r for r in reasons), reasons)


class TestFallbackMarker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = time.time()
        w.PENDING_DIR = self.tmp

    def _write(self, age, count=1, error="boom"):
        p = os.path.join(self.tmp, "testbot-nats-fallback.json")
        with open(p, "w") as fh:
            json.dump({"first_seen": self.now - age, "last_seen": self.now,
                       "count": count, "error": error}, fh)
        return p

    def test_young_watches_no_alert(self):
        self._write(60, count=12)
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertTrue(watching)

    def test_old_alerts_with_count_and_error(self):
        self._write(900, count=42, error="NATS connect fail: timeout")
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIn("42 failures", reason)
        self.assertIn("NATS connect fail", reason)
        self.assertTrue(watching)

    def test_unset_first_seen_uses_mtime_no_epoch_age(self):
        p = os.path.join(self.tmp, "testbot-nats-fallback.json")
        with open(p, "w") as fh:
            json.dump({"first_seen": 0, "count": 1, "error": "boom"}, fh)
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertTrue(watching)

    def test_absent_clean(self):
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertFalse(watching)


class TestDryRunAlert(unittest.TestCase):
    def test_dry_run_sends_nothing(self):
        self.assertTrue(
            w.send_alert("example-bot", "telegram-daemon-silence", "test reason",
                         dry_run=True))


if __name__ == "__main__":
    unittest.main()
