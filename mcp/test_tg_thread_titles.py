"""Tests for the Telegram-thread title bug (2026-12-01) in tg_stream.py.

A volatile last-active relative time ("Telegram 14h") used to ride along
in sidebar titles. The driver now strips it, but a target persisted
while titles were polluted must still validate against the clean live
title — otherwise _chat_exists rejects a real thread and the Mini App
reports the chat cannot be found.

Run: python3 test_tg_thread_titles.py
"""

import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# tg_stream imports tg_secure_form, which requires OWNER_ID at import
# (no default); the fixture value is a placeholder.
os.environ.setdefault("OWNER_ID", "111111111")
import tg_stream as s


class StripTest(unittest.TestCase):
    def test_real_names_untouched(self):
        self.assertEqual(s._strip_relative_time("Telegram"), "Telegram")
        self.assertEqual(s._strip_relative_time("Main chat"), "Main chat")
        self.assertEqual(
            s._strip_relative_time("Plan packing for graduation trip"),
            "Plan packing for graduation trip",
        )

    def test_live_polluted_titles(self):
        # Example thread titles with a volatile relative-time suffix.
        self.assertEqual(s._strip_relative_time("Telegram 14h"), "Telegram")
        self.assertEqual(
            s._strip_relative_time("Project Alpha \u2013 Tasks 21h"),
            "Project Alpha \u2013 Tasks",
        )
        self.assertEqual(s._strip_relative_time("Main chat just now"), "Main chat")

    def test_units_and_clock(self):
        for suffix in ("30s", "5m", "45min", "2h", "3hrs", "2d", "1w", "3mo", "1y", "2:30 PM"):
            self.assertEqual(s._strip_relative_time("Some thread " + suffix), "Some thread", suffix)

    def test_time_only_is_empty(self):
        self.assertEqual(s._strip_relative_time("14h"), "")
        self.assertEqual(s._strip_relative_time("just now"), "")

    def test_lookalikes_kept(self):
        self.assertEqual(
            s._strip_relative_time("Trading 20 dollars into 1000"),
            "Trading 20 dollars into 1000",
        )
        self.assertEqual(s._strip_relative_time("Party Dec 1"), "Party Dec 1")


class TitleMatchesTest(unittest.TestCase):
    def test_exact_and_substring_unchanged(self):
        self.assertTrue(s._title_matches("Telegram", "Telegram"))
        self.assertTrue(s._title_matches("Teleg", "Telegram"))
        self.assertTrue(s._title_matches("telegram", "Telegram"))
        self.assertFalse(s._title_matches("Tel", "Telegram"))  # M5: <4 chars, no substring
        self.assertFalse(s._title_matches("Other", "Telegram"))

    def test_stale_suffix_both_directions(self):
        self.assertTrue(s._title_matches("Telegram 14h", "Telegram"))
        self.assertTrue(s._title_matches("Telegram", "Telegram 14h"))
        self.assertTrue(s._title_matches("Main chat just now", "Main chat"))

    def test_bare_time_never_matches(self):
        self.assertFalse(s._title_matches("14h", "Telegram"))
        self.assertFalse(s._title_matches("Telegram", "14h"))


class ChatExistsTest(unittest.TestCase):
    def _fake_urlopen(self, chats):
        body = json.dumps({"chats": chats}).encode("utf-8")

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return body

        return Resp()

    def test_stale_suffixed_target_validates(self):
        chats = [
            {"title": "Main chat", "active": False, "index": 0, "id": None, "url": None},
            {"title": "Telegram", "active": False, "index": 1, "id": None, "url": None},
        ]
        with mock.patch.object(s.urllib.request, "urlopen", return_value=self._fake_urlopen(chats)):
            self.assertTrue(s._chat_exists("example-bot", "Telegram 14h"))
            self.assertTrue(s._chat_exists("example-bot", "Telegram"))
            self.assertFalse(s._chat_exists("example-bot", "No such thread xyz"))

    def test_unknown_bot_is_none(self):
        self.assertIsNone(s._chat_exists("no-such-bot", "Telegram"))


if __name__ == "__main__":
    unittest.main()
