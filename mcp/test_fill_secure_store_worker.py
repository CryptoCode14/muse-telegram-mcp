"""Dummy-only unit tests for fill_secure_store_worker.py (production worker).

No browser, no real secrets, no live Muse account. The shim HTTP path is
tested against an in-process stub server on 127.0.0.1. Run:
  python3 test_fill_secure_store_worker.py
"""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fill_secure_store_worker as w

DUMMY_PW = "TEST-DUMMY-SECRET-12345"
DUMMY_SITE = "https://example.invalid"
DUMMY_USER = "dummy-user"


def _make_filled(tmp, bot="example-bot", token="test-token-1234",
                 filled_at="2026-11-30T20:29:11+00:00", record_mtime=True):
    req_dir = os.path.join(tmp, "requests")
    bot_dir = os.path.join(tmp, bot)
    os.makedirs(req_dir, exist_ok=True)
    os.makedirs(bot_dir, exist_ok=True)
    rec = {"bot": bot, "purpose": "test", "created": "2026-11-30T20:00:00+00:00",
           "status": "filled", "filled_at": filled_at, "filled_by": 111111111,
           "site": DUMMY_SITE, "username": DUMMY_USER}
    with open(os.path.join(req_dir, token + ".json"), "w") as f:
        f.write(json.dumps(rec) + "\n")
    pw_path = os.path.join(bot_dir, "password.txt")
    with open(pw_path, "w") as f:
        f.write(DUMMY_PW + "\n")
    import time
    now = time.time()
    os.utime(pw_path, (now, now))
    if record_mtime:
        rec["password_mtime"] = now
        with open(os.path.join(req_dir, token + ".json"), "w") as f:
            f.write(json.dumps(rec) + "\n")
    return token


class _StubShim:
    """Tiny HTTP server mimicking the muse-mcp shim's /v1/health and
    /v1/muse/secure-store-fill endpoints. Records the last fill body."""

    def __init__(self, fill_status=200, fill_ok=True, logged_in=True):
        self.fill_status = fill_status
        self.fill_ok = fill_ok
        self.logged_in = logged_in
        self.last_fill = None
        self.fill_calls = 0
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/v1/health":
                    body = json.dumps({"loggedIn": stub.logged_in}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                if self.path == "/v1/muse/secure-store-fill":
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length)
                    stub.last_fill = json.loads(raw.decode())
                    stub.fill_calls += 1
                    body = json.dumps(
                        {"ok": stub.fill_ok, "site": stub.last_fill.get("site"),
                         "username": stub.last_fill.get("username")}).encode()
                    self.send_response(stub.fill_status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class TestProductionWorker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_base, self._orig_req = w.BASE_DIR, w.REQUEST_DIR
        self._orig_bots = w.BOTS
        w.BASE_DIR = self.tmp.name
        w.REQUEST_DIR = os.path.join(self.tmp.name, "requests")
        w.BOTS = {}
        self.stubs = []

    def tearDown(self):
        for s in self.stubs:
            s.stop()
        w.BASE_DIR, w.REQUEST_DIR, w.BOTS = self._orig_base, self._orig_req, self._orig_bots
        self.tmp.cleanup()

    def _stub(self, **kw):
        s = _StubShim(**kw)
        self.stubs.append(s)
        return s

    def _register_bot(self, stub, bot="example-bot"):
        # Point the shared BOTS_JSON registry at the stub shim.
        w.BOTS = {bot: {"display_name": "Example Bot", "shim_port": stub.port}}

    def test_shim_fill_success_deletes_password_and_marks_consumed(self):
        stub = self._stub()
        self._register_bot(stub)
        tok = _make_filled(self.tmp.name)
        ok, msg = w.fill_one(tok)  # production path: real shim HTTP call
        self.assertTrue(ok, msg)
        self.assertEqual(stub.fill_calls, 1)
        self.assertEqual(stub.last_fill["password"], DUMMY_PW)
        self.assertEqual(stub.last_fill["site"], DUMMY_SITE)
        self.assertEqual(stub.last_fill["username"], DUMMY_USER)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "example-bot", "password.txt")))
        with open(os.path.join(self.tmp.name, "requests", tok + ".json")) as f:
            self.assertEqual(json.load(f)["status"], "consumed")

    def test_shim_fill_failure_leaves_password_in_place(self):
        stub = self._stub(fill_status=500, fill_ok=False)
        self._register_bot(stub)
        tok = _make_filled(self.tmp.name)
        ok, _ = w.fill_one(tok)
        self.assertFalse(ok)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "example-bot", "password.txt")))
        with open(os.path.join(self.tmp.name, "requests", tok + ".json")) as f:
            self.assertEqual(json.load(f)["status"], "filled")

    def test_no_instance_refused(self):
        # other-bot has no registry entry -> no instance -> refuse, no fill.
        tok = _make_filled(self.tmp.name, bot="other-bot")
        ok, msg = w.fill_one(tok)
        self.assertFalse(ok)
        self.assertIn("no muse-mcp instance", msg)

    def test_shim_not_logged_in_refused(self):
        stub = self._stub(logged_in=False)
        self._register_bot(stub)
        tok = _make_filled(self.tmp.name)
        ok, msg = w.fill_one(tok)
        self.assertFalse(ok)
        self.assertIn("not logged in", msg)
        self.assertEqual(stub.fill_calls, 0)

    def test_registry_port_lookup(self):
        # shim_port_for_bot reads the shared registry, not per-bot env files.
        self.assertIsNone(w.shim_port_for_bot("example-bot"))
        w.BOTS = {"example-bot": {"display_name": "Example Bot", "shim_port": 8791},
                  "no-port-bot": {"display_name": "No Port"},
                  "bad-port-bot": {"display_name": "Bad Port", "shim_port": "abc"}}
        self.assertEqual(w.shim_port_for_bot("example-bot"), 8791)
        self.assertIsNone(w.shim_port_for_bot("no-port-bot"))
        self.assertIsNone(w.shim_port_for_bot("bad-port-bot"))
        self.assertIsNone(w.shim_port_for_bot("missing-bot"))

    def test_mtime_mismatch_refused(self):
        stub = self._stub()
        self._register_bot(stub)
        tok = _make_filled(self.tmp.name)
        # Rewrite the password file so its mtime no longer matches the receipt.
        import time
        pw_path = os.path.join(self.tmp.name, "example-bot", "password.txt")
        with open(pw_path, "w") as f:
            f.write(DUMMY_PW + "\n")
        os.utime(pw_path, (time.time() + 3600, time.time() + 3600))
        ok, msg = w.fill_one(tok)
        self.assertFalse(ok)
        self.assertIn("mtime", msg)
        self.assertEqual(stub.fill_calls, 0)
        self.assertTrue(os.path.exists(pw_path))

    def test_ambiguous_two_filled_same_bot_refused(self):
        stub = self._stub()
        self._register_bot(stub)
        t1 = _make_filled(self.tmp.name, token="tok111")
        _make_filled(self.tmp.name, token="tok222")
        ok, msg = w.fill_one(t1)
        self.assertFalse(ok)
        self.assertIn("ambiguous", msg)
        self.assertEqual(stub.fill_calls, 0)

    def test_dry_run_and_list_touch_nothing(self):
        tok = _make_filled(self.tmp.name)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = w.main(["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn(tok, buf.getvalue())
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "example-bot", "password.txt")))
        with open(os.path.join(self.tmp.name, "requests", tok + ".json")) as f:
            self.assertEqual(json.load(f)["status"], "filled")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = w.main(["--list"])
        self.assertEqual(rc, 0)
        self.assertIn(tok, buf.getvalue())

    def test_resolve_token_bot_mismatch_refused(self):
        _make_filled(self.tmp.name, bot="example-bot", token="tok123")
        token, err = w.resolve_token("tok123", bot="other-bot")
        self.assertIsNone(token)
        self.assertIn("belongs to", err)

    def test_no_secret_leaks_into_returned_messages(self):
        tok = _make_filled(self.tmp.name)
        ok, msg = w.fill_one(tok, lambda *a: (True, ""))
        self.assertTrue(ok)
        for secret in (DUMMY_PW, DUMMY_USER, DUMMY_SITE):
            self.assertNotIn(secret, msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
