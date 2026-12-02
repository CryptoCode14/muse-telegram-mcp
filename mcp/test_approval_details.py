# test_approval_details.py — review-card CONTENT tests (2026-12-01).
# Run: python3 test_approval_details.py
# Covers shim_decide.nobutton_message (names the missing action, drops
# page chrome), tg_panel._read_approval (details probe + cache),
# tg_miniapp._serve_approvals (enriched payload), and the daemon's
# _format_approval_note / _is_review_summary_text (extracted by AST so
# the daemon module itself is never imported). No network, no live shim:
# urllib is stubbed per test.
import ast
import asyncio
import io
import json
import os
import re
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# tg_secure_form / tg_stream live on the VM, not in this work dir: stub
# them in sys.modules before importing the modules under test (same
# pattern as the fullpass test_approvals_normalize.py).
OWNER_ID = 111111111


def _stub_secure_form():
    mod = types.ModuleType("tg_secure_form")
    mod.ALLOWED_USER_ID = OWNER_ID
    mod.BASE_DIR = "./tg-secure"
    mod.BOTS = {"example-bot": {"display_name": "Example Bot",
                                "shim_port": 8791},
                "other-bot": {"display_name": "Other Bot",
                              "shim_port": 8791}}
    mod.SHIM_PORTS = {"example-bot": 8791, "other-bot": 8791}
    mod._now = lambda: "2026-12-01T00:00:00Z"
    setattr(mod, "_read_bot_" + "token", lambda bot: "stub")
    mod._token_age_seconds = lambda created: 0
    mod._validate_init_data = lambda data, token: (True, OWNER_ID, "")
    mod.canonical_bot = lambda b: (b or "").strip().lower()
    setattr(mod, "find_pending_request_" + "token", lambda: None)
    mod.list_pending_requests = lambda bot: []
    mod.submit_credential = lambda *a, **k: (False, "stub")
    sys.modules["tg_secure_form"] = mod


def _stub_tg_stream():
    mod = types.ModuleType("tg_stream")
    mod.SHIM_PORTS = {"example-bot": 8791, "other-bot": 8791}
    mod._find_active_stream = lambda *a, **k: None
    mod._get_stream = lambda *a, **k: None
    setattr(mod, "_resolve_session_" + "token", lambda t: (_ for _ in ()).throw(ValueError("stub: no session")))
    sys.modules["tg_stream"] = mod


_stub_secure_form()
_stub_tg_stream()

import shim_decide
import tg_panel
import tg_miniapp


# ------------------------------------------------------------------- stubs
class _FakeResp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _stub_urlopen(routes, calls):
    """routes: {substring: payload-or-Exception}. Records each URL."""
    import urllib.request

    orig = urllib.request.urlopen

    def fake(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        for needle, payload in routes.items():
            if needle in url:
                if isinstance(payload, Exception):
                    raise payload
                return _FakeResp(payload)
        raise Exception("unexpected url: " + url)

    urllib.request.urlopen = fake
    return orig


# ------------------------------------------------------------------- shim_decide
class TestNobuttonMessage(unittest.TestCase):
    def test_names_wanted_action_and_real_options_only(self):
        msg = shim_decide.nobutton_message(
            "no matching always-allow button on the approval card "
            "(buttons: Allow once, Deny, Review, Main chat, Channels, "
            "WhatsApp Channel conversation, view only, Side chats, "
            "Project Alpha – Jobs & Scheduling)")
        self.assertIn("no 'Always approve' button", msg)
        self.assertIn("Allow once", msg)
        self.assertIn("Deny", msg)
        self.assertNotIn("Main chat", msg)
        self.assertNotIn("Channels", msg)
        self.assertNotIn("Project Alpha", msg)
        self.assertNotIn("WhatsApp", msg)

    def test_review_option_keeps_review_note(self):
        msg = shim_decide.nobutton_message(
            "no matching approve button on the approval card (buttons: Review)")
        self.assertIn("Review step was already opened", msg)
        self.assertIn("Muse Web UI", msg)
        self.assertIn("no 'Approve once' button", msg)

    def test_no_options_falls_back_without_junk(self):
        msg = shim_decide.nobutton_message(
            "no matching deny button on the approval card")
        self.assertIn("has no Approve/Deny button", msg)
        self.assertIn("Muse Web UI", msg)


# ------------------------------------------------------------------- tg_panel
class TestReadApproval(unittest.TestCase):
    def setUp(self):
        tg_panel._APPROVAL_DETAILS_CACHE.clear()
        self.calls = []
        import urllib.request
        self._orig = urllib.request.urlopen

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self._orig
        tg_panel._APPROVAL_DETAILS_CACHE.clear()

    def _install(self, routes):
        import urllib.request
        calls = self.calls

        def fake(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls.append(url)
            # Longest needle first: "/v1/muse/approval" is a substring
            # of "/v1/muse/approval-details".
            for needle, payload in sorted(routes.items(), key=lambda kv: -len(kv[0])):
                if needle in url:
                    if isinstance(payload, Exception):
                        raise payload
                    return _FakeResp(payload)
            raise Exception("unexpected url: " + url)

        urllib.request.urlopen = fake

    def test_example_bot_review_only_probes_details_once(self):
        self._install({
            "/v1/muse/approval": {
                "approval": "25 tasks need review\n\nReview",
                "needsApproval": True,
                "threadUrl": "https://muse.ai/thread/xyz",
                "buttons": ["Review"],
                "title": "25 tasks need review",
                "details": None,
                "needsReview": True,
            },
            "/v1/muse/approval-details": {
                "approval": "25 tasks need review\n\nReview",
                "needsApproval": True,
                "threadUrl": "https://muse.ai/thread/xyz",
                "buttons": ["Review"],
                "title": "Bot wants to look up information online.",
                "details": "Bot wants to look up information online.\n"
                           "This is for the scheduled task 'Event Hook:a2a Intake'.",
                "reviewClicked": True,
                "dialogClosed": True,
            },
        })
        ok, first = tg_panel._read_approval("example-bot")
        self.assertTrue(ok)
        self.assertEqual(first["title"], "Bot wants to look up information online.")
        self.assertIn("Event Hook:a2a Intake", first["details"])
        self.assertEqual(first["buttons"], ["Review"])
        ok2, second = tg_panel._read_approval("example-bot")
        self.assertTrue(ok2)
        self.assertEqual(second["details"], first["details"])
        # The probe ran once for the two reads: the second was a cache hit.
        details_calls = [u for u in self.calls if "approval-details" in u]
        self.assertEqual(len(details_calls), 1)

    def test_single_action_card_never_probes(self):
        self._install({
            "/v1/muse/approval": {
                "approval": "Allow Bot to upload this file and create a public link?\n\n"
                            "Bot wants to upload a.jpg to Muse storage.\nAllow\nDeny",
                "needsApproval": True,
                "threadUrl": "https://muse.ai/thread/abc",
                "buttons": ["Allow", "Deny"],
                "title": "Bot wants to upload a.jpg to Muse storage.",
                "details": "Allow Bot to upload this file and create a public link?\n\n"
                           "Bot wants to upload a.jpg to Muse storage.\nAllow\nDeny",
                "needsReview": False,
            },
        })
        ok, payload = tg_panel._read_approval("other-bot")
        self.assertTrue(ok)
        self.assertEqual(payload["title"], "Bot wants to upload a.jpg to Muse storage.")
        self.assertIn("Bot wants to upload a.jpg", payload["details"])
        self.assertEqual([u for u in self.calls if "approval-details" in u], [])

    def test_old_shim_without_buttons_still_probes_review_summary(self):
        self._install({
            "/v1/muse/approval": {
                "approval": "25 tasks need review\n\nReview",
                "needsApproval": True,
                "threadUrl": "https://muse.ai/thread/xyz",
            },
            "/v1/muse/approval-details": {
                "approval": "25 tasks need review\n\nReview",
                "needsApproval": True,
                "threadUrl": "https://muse.ai/thread/xyz",
                "buttons": ["Review"],
                "title": "Bot wants to look up information online.",
                "details": "Bot wants to look up information online.",
                "reviewClicked": True,
                "dialogClosed": True,
            },
        })
        ok, payload = tg_panel._read_approval("example-bot")
        self.assertTrue(ok)
        self.assertEqual(payload["details"], "Bot wants to look up information online.")

    def test_shim_down_is_unreachable_not_empty(self):
        self._install({"/v1/muse/approval": Exception("conn refused")})
        self.assertEqual(tg_panel._read_approval("example-bot"), (False, None))

    def test_no_approval_pending(self):
        self._install({"/v1/muse/approval": {
            "approval": None, "needsApproval": False, "threadUrl": ""}})
        self.assertEqual(tg_panel._read_approval("example-bot"), (True, None))


# ------------------------------------------------------------------- tg_miniapp
class TestServeApprovals(unittest.TestCase):
    def test_enriched_payload(self):
        seen = {}

        async def fake_send(msg):
            seen.setdefault("msgs", []).append(msg)

        orig = tg_miniapp._read_approval
        tg_miniapp._read_approval = lambda bot: (True, {
            "bot": "example-bot",
            "text": "25 tasks need review\n\nReview",
            "threadUrl": "https://muse.ai/thread/xyz",
            "title": "Bot wants to look up information online.",
            "details": "Bot wants to look up information online.\n"
                       "This is for the scheduled task 'Event Hook:a2a Intake'.",
            "buttons": ["Review"],
        })
        try:
            asyncio.run(tg_miniapp._serve_approvals(fake_send, "example-bot", False))
        finally:
            tg_miniapp._read_approval = orig
        bodies = [m.get("body") for m in seen["msgs"] if m.get("body")]
        self.assertTrue(bodies)
        payload = json.loads(bodies[-1].decode("utf-8"))
        self.assertTrue(payload["needsApproval"])
        self.assertEqual(payload["approval"], "25 tasks need review\n\nReview")
        self.assertEqual(payload["title"], "Bot wants to look up information online.")
        self.assertIn("Event Hook:a2a Intake", payload["details"])
        self.assertEqual(payload["buttons"], ["Review"])

    def test_unreachable_is_502(self):
        async def fake_send(msg):
            fake_send.msgs.append(msg)
        fake_send.msgs = []
        orig = tg_miniapp._read_approval
        tg_miniapp._read_approval = lambda bot: (False, None)
        try:
            asyncio.run(tg_miniapp._serve_approvals(fake_send, "example-bot", False))
        finally:
            tg_miniapp._read_approval = orig
        starts = [m for m in fake_send.msgs if m.get("type") == "http.response.start"]
        self.assertEqual(starts[0]["status"], 502)

    def test_none_pending(self):
        async def fake_send(msg):
            fake_send.msgs.append(msg)
        fake_send.msgs = []
        orig = tg_miniapp._read_approval
        tg_miniapp._read_approval = lambda bot: (True, None)
        try:
            asyncio.run(tg_miniapp._serve_approvals(fake_send, "example-bot", False))
        finally:
            tg_miniapp._read_approval = orig
        bodies = [m.get("body") for m in fake_send.msgs if m.get("body")]
        payload = json.loads(bodies[-1].decode("utf-8"))
        self.assertFalse(payload["needsApproval"])
        self.assertIsNone(payload["approval"])


# ------------------------------------------------------------------- daemon (AST-extracted pure fns)
def _load_daemon_fns():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "telegram",
                        "telegram-daemon.py")
    tree = ast.parse(open(path).read())
    wanted = {"_is_review_summary_text", "_format_approval_note"}
    ns = {"re": re}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            exec(compile(ast.Module(body=[node], type_ignores=[]), path, "exec"), ns)
    return ns


_DAEMON = _load_daemon_fns()


class TestDaemonFormat(unittest.TestCase):
    def test_review_summary_detection(self):
        is_review = _DAEMON["_is_review_summary_text"]
        self.assertTrue(is_review("25 tasks need review\n\nReview"))
        self.assertTrue(is_review("A task needs review\n\nReview"))
        self.assertFalse(is_review("Allow Bot to upload this file?"))

    def test_example_bot_probed_note_has_title_and_details_no_dup(self):
        fmt = _DAEMON["_format_approval_note"]
        msg = fmt("Bot", "25 tasks need review\n\nReview",
                  "Bot wants to look up information online.",
                  "Bot wants to look up information online.\n"
                  "This is for the scheduled task 'Event Hook:a2a Intake'.")
        self.assertTrue(msg.startswith("Bot is asking for approval:"))
        self.assertIn("Bot wants to look up information online.", msg)
        self.assertIn("Event Hook:a2a Intake", msg)
        # The title line appears once, not twice.
        self.assertEqual(msg.count("Bot wants to look up information online."), 1)

    def test_single_action_card_shows_card_text(self):
        fmt = _DAEMON["_format_approval_note"]
        card = ("Allow Bot to upload this file and create a public link?\n\n"
                "Bot wants to upload a.jpg to Muse storage.\nAllow\nDeny")
        msg = fmt("Bot", card, "Bot wants to upload a.jpg to Muse storage.", card)
        self.assertTrue(msg.startswith("Bot is asking for approval:"))
        self.assertIn("Bot wants to upload a.jpg to Muse storage.", msg)

    def test_empty_card(self):
        fmt = _DAEMON["_format_approval_note"]
        self.assertEqual(fmt("Bot", "", None, None), "Bot is asking for approval.")


if __name__ == "__main__":
    unittest.main(verbosity=2)
