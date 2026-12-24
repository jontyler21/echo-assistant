#!/usr/bin/env python3
"""With ECHO_LOG_TEXT=off nothing that was said reaches the service log. Every request goes through the listener's own handle(), with
no network, no Echo and no model, so each one runs its error paths too."""
import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.update(HOME=TMP, ECHO_LOG_TEXT="off", ECHO_HEARD_LOG="", ECHO_LOCAL_LOG=TMP + "/l.jsonl", ECHO_LOCAL_STATUS=TMP + "/s.json", ECHO_BRAIN="on", ECHO_LOOKUP="on",
                  ECHO_NOTES_FILE=TMP + "/n.json", ECHO_REMINDERS_FILE=TMP + "/r.json", ECHO_TIMERS_FILE=TMP + "/t.json", ECHO_KITCHEN_DIR=TMP + "/k",
                  ECHO_LOCAL_ENDPOINTS="1:none", ECHO_HA_URL="http://127.0.0.1:1", ECHO_SEARX_URL="http://127.0.0.1:1/search")
import echo_brain as B  # noqa: E402
import echo_listener as L  # noqa: E402

M = "zebra marmalade"
SAID = [f"play {M}", f"play {M} on spotify", f"set a {M} timer for ten minutes", f"cancel the {M} timer", f"remind me to buy {M} tomorrow at nine", f"add {M} to the shopping list",
        f"take {M} off the shopping list", f"leave a note that {M} is ready", f"what did I note about {M}", f"look up {M}", f"what is the latest news about {M}", f"how do I cook {M}",
        f"ask claude about {M}", f"open {M} on the tv", f"search for {M} on youtube", f"when is {M}", f"set the volume to {M}", f"{M}", f"who won the {M} game", f"leave a message for {M}"]


class Log(unittest.TestCase):
    def go(self, text, decide):
        out = io.StringIO()
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lambda *a, **k: None

        async def say(t, *a, **k):
            return None

        async def run():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(lis.handle(text), 12)
        lis.say = say
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), mock.patch.object(L.echo_actions.B, "decide", decide):
            asyncio.run(run())
        return out.getvalue()

    def test_no_words_in_the_log(self):
        def down(*a, **k):
            raise B.Bad(f"unusable answer: {M}")

        def picks(*a, **k):
            return picks.calls
        for text in SAID:
            log = self.go(text, down)
            self.assertNotRegex(log.lower(), "zebra|marmalade", text)
        for name, args in (("music", {"action": "play", "query": M}), ("timer", {"action": "set", "seconds": 60, "name": M}), ("note", {"action": "add", "text": M}), ("web_search", {"query": M, "question": M}),
                           ("ask_claude", {"question": M}), ("shopping_list", {"action": "add", "items": [M]}), ("cooking", {"action": "start", "dish": M}), ("answer", {"text": M}), ("home", {"command": M}),
                           ("tv", {"action": "play", "title": M}), ("reminder", {"action": "set", "text": M, "when": "tomorrow at nine"}), ("message", {"action": "send", "to": M})):
            picks.calls = [B.Call(name, args)]
            log = self.go(f"{name} {M}", picks)
            self.assertIn("brain", log)
            self.assertNotRegex(log.lower(), "zebra|marmalade", name)

    def test_the_words_are_there_when_switched_on(self):
        with mock.patch.object(L, "LOG_TEXT", True):
            self.assertEqual(L.T(M), M)
        self.assertEqual(L.T(M), "(2 words)")


if __name__ == "__main__":
    unittest.main()
