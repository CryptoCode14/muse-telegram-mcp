"""Test the watchdog throttle fix.
Simulates shim reads: error / clear / pending, and checks the state
record survives failures and is only forgotten after 3 clean clears.
Run from the repo root:
    python3 watchdog/tests/test_watchdog_throttle.py
"""
import io
import json
import os
import sys
import types
import unittest

WATCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      'approval-block-watch.py')

# Stub shim_decide BEFORE import (live store has bot records; must not
# auto-decide anything in this test).
stub = types.ModuleType('shim_decide')
stub.has_always_records = lambda bot: False
sys.modules['shim_decide'] = stub

import importlib.util
spec = importlib.util.spec_from_file_location('watch', WATCH)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return self._b


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        self.state_path = '/tmp/watch-test-state.json'
        w.STATE_FILE = self.state_path
        self.sent_dms = []
        self.sent_btns = []
        w.send_owner_dm = lambda text: self.sent_dms.append(text) or True
        w.send_approve_button = lambda bot, text: self.sent_btns.append((bot, text)) or True
        # Only example-bot matters; shrink BOTS so the test is fast and isolated.
        w.BOTS = {'example-bot': {'port': 8791, 'name': 'Bot'}}
        self.mode = {}  # port -> 'pending' | 'clear' | 'error'
        self.text = '25 tasks need review\n\nReview'

    def _urlopen(self, url, timeout=10):
        mode = self.mode.get(8791, 'clear')
        if mode == 'error':
            raise TimeoutError('timed out')
        if mode == 'pending':
            return FakeResp({'approval': self.text})
        return FakeResp({'approval': None})

    def run_main(self):
        import urllib.request
        real = urllib.request.urlopen
        urllib.request.urlopen = self._urlopen
        try:
            w.main()
        finally:
            urllib.request.urlopen = real

    def state(self):
        with open(self.state_path) as f:
            return json.load(f)

    def write_state(self, rec):
        with open(self.state_path, 'w') as f:
            json.dump({'example-bot': rec}, f)

    def test_error_keeps_record(self):
        self.write_state({'digest': 'abc', 'notified_at': 1000, 'approval': 'x'})
        self.mode[8791] = 'error'
        self.run_main()
        self.assertIn('example-bot', self.state())
        self.assertEqual(self.sent_dms, [])
        self.assertEqual(self.sent_btns, [])

    def test_three_clears_forget(self):
        self.write_state({'digest': 'abc', 'notified_at': 1000, 'approval': 'x'})
        self.mode[8791] = 'clear'
        self.run_main()
        self.assertIn('example-bot', self.state())
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 1)
        self.run_main()
        self.assertIn('example-bot', self.state())
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 2)
        self.run_main()
        self.assertNotIn('example-bot', self.state())

    def test_error_between_clears_does_not_reset_or_delete(self):
        self.write_state({'digest': 'abc', 'notified_at': 1000, 'approval': 'x'})
        self.mode[8791] = 'clear'
        self.run_main()
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 1)
        self.mode[8791] = 'error'
        self.run_main()
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 1)
        self.mode[8791] = 'clear'
        self.run_main()
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 2)
        self.run_main()
        self.assertNotIn('example-bot', self.state())

    def test_pending_resets_streak_and_throttle_still_holds(self):
        import hashlib
        digest = hashlib.sha256(self.text.encode()).hexdigest()[:16]
        self.write_state({'digest': digest, 'notified_at': 1700000000,
                          'approval': 'x', 'clear_streak': 2})
        self.mode[8791] = 'pending'
        import time
        real_time = time.time
        time.time = lambda: 1700000000 + 100  # 100 s after notify: throttled
        try:
            self.run_main()
        finally:
            time.time = real_time
        # No re-notify (throttle holds) and streak reset to 0.
        self.assertEqual(self.sent_dms, [])
        self.assertEqual(self.state()['example-bot'].get('clear_streak'), 0)

    def test_pending_after_throttle_expiry_notifies(self):
        import hashlib
        digest = hashlib.sha256(self.text.encode()).hexdigest()[:16]
        self.write_state({'digest': digest, 'notified_at': 1700000000,
                          'approval': 'x'})
        self.mode[8791] = 'pending'
        import time
        real_time = time.time
        time.time = lambda: 1700000000 + 901  # past 15-min throttle
        try:
            self.run_main()
        finally:
            time.time = real_time
        self.assertEqual(len(self.sent_dms), 1)
        self.assertEqual(len(self.sent_btns), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
