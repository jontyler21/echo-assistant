#!/usr/bin/env python3
"""Tests for echo_messages. Run: python3 test_messages.py"""
import os
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_messages as m
import voice_commands


class Match(unittest.TestCase):
    def test_record(self):
        for said, to, body in (("Leave a message for Alice", "Alice", ""),
                               ("leave a voice message for Bob.", "Bob", ""),
                               ("Hey Jarvis, record a message for Alice", "Alice", ""),
                               ("leave Alice a message", "Alice", ""),
                               ("leave a message", "", ""),
                               ("Leave a message for Alice saying dinner is at seven", "Alice", "Dinner is at seven"),
                               ("leave a message for Alice: back by six", "Alice", "Back by six")):
            i, a = m.match(said)
            self.assertEqual((i, a["to"], a["body"]), ("record", to, body), said)

    def test_play_and_clear(self):
        for said in ("play the messages", "Play my messages.", "any messages?", "do we have any messages", "read the messages",
                     "what are my messages", "check my messages"):
            self.assertEqual(m.match(said)[0], "play", said)
        for said in ("clear the messages", "delete all the messages"):
            self.assertEqual(m.match(said)[0], "clear", said)

    def test_other_speech_is_left_alone(self):
        for said in ("leave a note buy milk", "send a text message to mom", "play some music", "what is the weather",
                     "message Alice on whatsapp", "play the news", "turn off the messages app"):
            self.assertEqual(m.match(said), (None, None), said)

    def test_cancel_words(self):
        for said in ("never mind", "Cancel.", "forget it", "no message"):
            self.assertTrue(m.is_cancel(said), said)
        self.assertFalse(m.is_cancel("dinner is at seven"))

    def test_the_hook_must_run_before_the_listener_command_table(self):
        # "play the messages" is a Spotify command to voice_commands, so the listener checks household phrases first
        self.assertEqual(voice_commands.match("play the messages")[0], "spotify.play")
        self.assertEqual(m.match("play the messages")[0], "play")


class Store(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.clock = [1000.0]
        self.box = m.Box(os.path.join(t.name, "box"), clock=lambda: self.clock[0])
        self.pcm = b"\x10\x00" * m.RATE      # one second

    def test_save_play_delete(self):
        item = self.box.add("Alice", self.pcm)
        self.assertEqual((item["to"], item["secs"]), ("Alice", 1.0))
        self.assertEqual(os.stat(os.path.join(self.box.dir, f"{item['id']}.wav")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.box.dir).st_mode & 0o777, 0o700)
        with wave.open(os.path.join(self.box.dir, f"{item['id']}.wav")) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (16000, 1, 16000))
        self.assertEqual(self.box.wav(item)[:4], b"RIFF")
        self.box.delete(item)
        self.assertEqual(self.box.list(), [])
        self.assertEqual([n for n in os.listdir(self.box.dir) if n.endswith(".wav")], [])

    def test_full_box_and_empty_audio_are_refused(self):
        for _ in range(m.MAX_MESSAGES):
            self.clock[0] += 1
            self.assertIsNotNone(self.box.add("x", self.pcm))
        self.clock[0] += 1
        self.assertIsNone(self.box.add("x", self.pcm))
        self.assertEqual(len([n for n in os.listdir(self.box.dir) if n.endswith(".wav")]), m.MAX_MESSAGES)
        self.assertIsNone(m.Box(self.box.dir + "2").add("x", b"\0\0" * 100))

    def test_long_audio_is_cut(self):
        item = self.box.add("x", b"\x01\x00" * (m.RATE * 100))
        self.assertEqual(item["secs"], float(m.MAX_SECONDS))

    def test_clear_and_announce(self):
        self.box.add("Alice", self.pcm)
        self.clock[0] += 1
        self.box.add("", self.pcm)
        self.assertEqual([i["to"] for i in self.box.list()], ["Alice", "everyone"])
        self.assertTrue(m.announce_text(self.box.list()[0]).startswith("Message for Alice, left at "))
        self.box.clear()
        self.assertEqual(self.box.list(), [])


if __name__ == "__main__":
    unittest.main()
