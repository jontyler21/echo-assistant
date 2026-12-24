"""Offline tests for stt_clean() (Qwen3-ASR non-speech fillers and bias-prompt echoes) and the lead-verb
fold for Qwen3-style transcripts. Run: python3 -I test_stt_clean.py"""
import os
import sys
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import voice_commands as VC  # noqa: E402


class SttClean(unittest.TestCase):
    def test_noise_words_are_empty(self):
        for t in ("The.", "Hmm.", "uh", " Oh! ", "I.", "(laughter)", "Hey."):
            self.assertEqual(L.stt_clean(t), "", t)

    def test_prompt_echo_is_empty(self):
        self.assertEqual(L.stt_clean("Vocabulary: Claude, Spotify, Jarvis, Echo, thermostat, living room, kitchen."), "")
        self.assertEqual(L.stt_clean("Apple, Google, Spotify, Jarvis, Echo, thermostat, living room, kitchen."), "")

    def test_real_commands_kept(self):
        for t in ("Pause.", "Yes.", "No.", "Play the Red Hot Chili Peppers.", "The weather?",
                  "Turn on the kitchen and living room lights.", "Play Claude, Spotify, Echo.", ""):
            self.assertEqual(L.stt_clean(t), t.strip(), t)

    def test_switch_off(self):
        old = L.STT_NOISE_FILTER
        L.STT_NOISE_FILTER = False
        try:
            self.assertEqual(L.stt_clean("The."), "The.")
        finally:
            L.STT_NOISE_FILTER = old

    def test_default_on(self):
        self.assertTrue(L.STT_NOISE_FILTER or os.environ.get("ECHO_STT_NOISE_FILTER") == "0")


class QwenStyle(unittest.TestCase):
    """Transcripts as Qwen3-ASR wrote them in the voice-model survey."""

    def test_past_tense_verbs(self):
        self.assertEqual(VC.match("Played.", {"music_playing": True})[0], "spotify.resume")
        self.assertEqual(L.route("Played."), ("music", "resume"))
        self.assertTrue(L.complete_command("Played."))
        self.assertEqual(VC.match("Paused the dog watcher.")[0], "dog.pause")
        self.assertEqual(VC.match("Approved session FF.")[0], "claude.approve")
        self.assertEqual(VC.match("Summarized today.")[0], "claude.summarize_today")
        self.assertEqual(VC.match("Cue up Bohemian Rhapsody.")[0], "spotify.queue")
        self.assertEqual(L.route("Skipped."), ("music", "next"))

    def test_fold_first_word_only(self):
        self.assertEqual(VC.fold_lead_verb("what played last"), "what played last")
        self.assertEqual(L.route("Play the song that played yesterday."), ("music", "play:the song that played yesterday"))

    def test_quoted_titles_and_number_words(self):
        self.assertEqual(VC.match('Play "Blinding Lights" by The Weekend.')[0], "spotify.play")
        self.assertEqual(VC.match("Sleep timer twenty minutes.")[0], "spotify.sleep_timer")
        self.assertEqual(VC.match("Music volume six.")[1], {"level": 6})


if __name__ == "__main__":
    unittest.main()
