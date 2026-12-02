"""Dummy-only tests for the tg_secure_form.py 409 guard + receipt/mtime.

Runs against a temp BASE_DIR (never the live secure-form directory).
Covers:
  - first submit succeeds and records receipt + password_mtime
  - second submit for the same bot while one is outstanding -> 409
  - submit for a different bot is NOT blocked by the first bot's request
  - re-submit on the same (consumed) token -> 409 "nothing to fill"
  - wrong-user initData still 403 ("wrong user"); correctly signed
    initData for the allowed user validates
  - password file stays 0600

Dummy values only: TEST-DUMMY-SECRET-12345, https://example.invalid.
Run: python3 test_tg_secure_form_409.py
"""

import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# tg_secure_form requires OWNER_ID at import (no default); the fixture
# value is a placeholder, matching ALLOWED below.
os.environ.setdefault("OWNER_ID", "111111111")
import tg_secure_form as f

DUMMY_PW = "TEST-DUMMY-SECRET-12345"
DUMMY_SITE = "https://example.invalid"
DUMMY_USER = "dummy-user"
FAKE_BOT_TOKEN = "123456:FAKE-DUMMY-TOKEN"
ALLOWED = 111111111


def _make_init_data(bot_token, user_id, auth_date=None):
    """Craft a correctly signed Telegram WebApp initData string."""
    auth_date = auth_date if auth_date is not None else int(time.time())
    user = json.dumps({"id": user_id, "first_name": "Dummy"}, separators=(",", ":"))
    params = {"auth_date": str(auth_date), "user": user}
    data_check_string = "\n".join("%s=%s" % (k, params[k]) for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    params["hash"] = calc
    return urllib.parse.urlencode(params)


class TestSecureForm409(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self._saved = {k: getattr(f, k) for k in
                       ("BASE_DIR", "TOKEN_DIR", "REQUEST_DIR",
                        "LEGACY_TOKEN_FILE", "LEGACY_PASSWORD_FILE",
                        "LEGACY_STATUS_FILE")}
        f.BASE_DIR = base
        f.TOKEN_DIR = os.path.join(base, "tokens")
        f.REQUEST_DIR = os.path.join(base, "requests")
        f.LEGACY_TOKEN_FILE = os.path.join(base, "form-token")
        f.LEGACY_PASSWORD_FILE = os.path.join(base, "password.txt")
        f.LEGACY_STATUS_FILE = os.path.join(base, "status.json")
        # Fake bot token for example-bot so initData validation can run.
        token_env = os.path.join(base, "example-bot-token.env")
        with open(token_env, "w") as fh:
            fh.write("TELEGRAM_BOT_TOKEN=%s\n" % FAKE_BOT_TOKEN)
        self._saved_sources = dict(f.BOT_TOKEN_SOURCES)
        f.BOT_TOKEN_SOURCES["example-bot"] = ("env", token_env)
        # Second placeholder bot, for the cross-bot test: it needs an
        # alias so new_token() accepts it (no token source needed —
        # submit_credential never reads the token).
        self._saved_aliases = dict(f.BOT_ALIASES)
        f.BOT_ALIASES["other-bot"] = "other-bot"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(f, k, v)
        f.BOT_TOKEN_SOURCES.clear()
        f.BOT_TOKEN_SOURCES.update(self._saved_sources)
        f.BOT_ALIASES.clear()
        f.BOT_ALIASES.update(self._saved_aliases)
        self.tmp.cleanup()

    def _submit(self, token, bot="example-bot", pw=DUMMY_PW):
        return f.submit_credential(token, bot, "test purpose", False,
                                   DUMMY_SITE, DUMMY_USER, pw, ALLOWED)

    def test_first_submit_ok_records_receipt_and_mtime(self):
        tok = f.new_token("example-bot", "test purpose")
        self.assertTrue(tok)
        status, payload = self._submit(tok)
        self.assertEqual(status, 200, payload)
        self.assertIn("receipt", payload)
        with open(os.path.join(f.REQUEST_DIR, tok + ".json")) as fh:
            rec = json.load(fh)
        self.assertEqual(rec["status"], "filled")
        self.assertEqual(rec["receipt"], payload["receipt"])
        self.assertIsInstance(rec.get("password_mtime"), float)
        pw_path = os.path.join(f.BASE_DIR, "example-bot", "password.txt")
        self.assertAlmostEqual(rec["password_mtime"], os.path.getmtime(pw_path), delta=2)
        self.assertEqual(oct(os.stat(pw_path).st_mode & 0o777), "0o600")
        with open(pw_path) as fh:
            self.assertEqual(fh.read().strip(), DUMMY_PW)

    def test_second_submit_same_bot_409(self):
        tok1 = f.new_token("example-bot", "first")
        status, _ = self._submit(tok1)
        self.assertEqual(status, 200)
        tok2 = f.new_token("example-bot", "second")
        status, payload = self._submit(tok2)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "previous credential not yet stored")
        # The first password file is untouched.
        with open(os.path.join(f.BASE_DIR, "example-bot", "password.txt")) as fh:
            self.assertEqual(fh.read().strip(), DUMMY_PW)
        # The second request is still pending, not filled.
        with open(os.path.join(f.REQUEST_DIR, tok2 + ".json")) as fh:
            self.assertEqual(json.load(fh)["status"], "pending")

    def test_other_bot_not_blocked(self):
        tok1 = f.new_token("example-bot", "first")
        self.assertEqual(self._submit(tok1)[0], 200)
        tok2 = f.new_token("other-bot", "other bot")
        status, _ = f.submit_credential(tok2, "other-bot", "other bot", False,
                                        DUMMY_SITE, DUMMY_USER, DUMMY_PW, ALLOWED)
        self.assertEqual(status, 200)

    def test_same_token_double_submit_409_nothing_to_fill(self):
        tok = f.new_token("example-bot", "once")
        self.assertEqual(self._submit(tok)[0], 200)
        # Token was invalidated on first submit; simulate a replay with the
        # same token value by re-creating the token file (as a stale client
        # would send): the filled-request check fires first.
        with open(os.path.join(f.TOKEN_DIR, tok + ".json"), "w") as fh:
            fh.write(json.dumps({"bot": "example-bot", "purpose": "once",
                                 "created": "2026-11-30T00:00:00Z"}) + "\n")
        status, payload = self._submit(tok)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "nothing to fill")

    def test_wrong_user_init_data_403(self):
        init_data = _make_init_data(FAKE_BOT_TOKEN, 999999)
        ok, user_id, err = f._validate_init_data(init_data, FAKE_BOT_TOKEN)
        self.assertFalse(ok)
        self.assertEqual(err, "wrong user")

    def test_allowed_user_init_data_validates(self):
        init_data = _make_init_data(FAKE_BOT_TOKEN, ALLOWED)
        ok, user_id, err = f._validate_init_data(init_data, FAKE_BOT_TOKEN)
        self.assertTrue(ok, err)
        self.assertEqual(user_id, ALLOWED)

    def test_bad_signature_init_data_403(self):
        init_data = _make_init_data("different-token", ALLOWED)
        ok, _, err = f._validate_init_data(init_data, FAKE_BOT_TOKEN)
        self.assertFalse(ok)
        self.assertEqual(err, "bad initData signature")

    def test_no_secret_in_error_payloads(self):
        tok1 = f.new_token("example-bot", "first")
        self.assertEqual(self._submit(tok1)[0], 200)
        tok2 = f.new_token("example-bot", "second")
        status, payload = self._submit(tok2)
        self.assertEqual(status, 409)
        blob = json.dumps(payload)
        for secret in (DUMMY_PW, DUMMY_USER, DUMMY_SITE):
            self.assertNotIn(secret, blob)


if __name__ == "__main__":
    unittest.main(verbosity=2)
