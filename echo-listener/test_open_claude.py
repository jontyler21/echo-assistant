"""'Open/Show Claude' voice command .

Example: window audio 'Yes. Show Claude!' -> speech in the window, then the final
transcript came back '' and the command was dropped. window_fallback() now keeps the window
transcript; these tests check that and that the real phrasings reach the Claude page.
"""
import unittest

import echo_listener as e
import voice_commands as vc


def routed(text):
    """What the listener would do with a cleaned transcript: a voice intent first, else route()."""
    it, _ = vc.match(text)
    if it:
        return it
    return e.route(text)[0]


def final_text(win_heard, final):
    """The capture's transcript handling for a command said in the ack window."""
    t = e.window_fallback(final, win_heard)
    clean = e.strip_ack(t)
    return e._ACK_TAIL.sub("", e.strip_ack(e._WAKE_LEAD.sub("", clean)))


OPEN = ("claude.open", "claude")


class WindowFallback(unittest.TestCase):
    def test_words_only_in_the_window(self):
        t = final_text("Yes. Show Claude!", "")
        self.assertEqual(t, "Show Claude!")
        self.assertIn(routed(t), OPEN)

    def test_final_only_ack(self):
        self.assertEqual(final_text("Yes. Open Claude.", "Yes."), "Open Claude.")

    def test_final_kept_when_it_has_words(self):
        self.assertEqual(e.window_fallback("Yes. Open Claude page.", "Yes. Open"), "Yes. Open Claude page.")

    def test_quiet_window_keeps_final(self):
        self.assertEqual(e.window_fallback("", ""), "")
        self.assertEqual(e.window_fallback("", "Yes."), "")


class Phrasings(unittest.TestCase):
    def test_open_phrases(self):
        for t in ["Open Claude.", "Show Claude.", "Show me Claude.", "Open the Claude page.",
                  "Show the Claude screen.", "Open cloud.", "Show clod.", "Open claw.", "Open clog.",
                  "Show Claude!", "Know Claude.", "Hey Jarvis, open Claude."]:
            self.assertIn(routed(e.window_words(t)), OPEN, t)

    def test_status_phrase(self):
        self.assertEqual(routed("What is Claude doing?"), "claude.status")

    def test_bridge_unchanged(self):
        it, args = vc.match("Claude, open the garage.")
        self.assertEqual(it, "claude.ask")
        self.assertEqual(args["text"], "open the garage")


if __name__ == "__main__":
    unittest.main()
