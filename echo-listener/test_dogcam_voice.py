#!/usr/bin/env python3
"""Tests for echo_dogcam (privacy mode by voice) and the dog answers fed by the dog-camera service. Run: python3 test_dogcam_voice.py"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_dogcam as d
import voice_commands


class Match(unittest.TestCase):
    def test_privacy(self):
        for t in ("turn on privacy mode", "Turn on the camera privacy mode", "privacy mode on", "cover the camera", "enable privacy mode",
                  "Hey Jarvis, turn privacy mode on", "turn on the living room camera privacy"):
            self.assertEqual(d.match(t), ("privacy", {"on": True}), t)
        for t in ("turn off privacy mode", "privacy mode off", "uncover the camera", "disable the camera privacy mode", "turn privacy mode off"):
            self.assertEqual(d.match(t), ("privacy", {"on": False}), t)

    def test_other_speech_is_left_alone(self):
        for t in ("turn on the TV", "what time is it", "privacy policy", "is the dog in view", "turn on the light", "cover the pool", "where is the remote"):
            self.assertEqual(d.match(t), (None, None), t)

    def test_the_old_command_table_reads_privacy_as_pause_so_the_hook_must_run_first(self):
        self.assertEqual(voice_commands.match("turn on privacy mode")[0], "dog.pause")      # the old meaning: pause the dog watcher
        self.assertEqual(d.match("turn on privacy mode")[0], "privacy")                     # now: the lens cover (the listener checks this first)


class HA:
    def __init__(self):
        self.calls = []

    def service(self, domain, service, data):
        self.calls.append((domain, service, data))


class Handle(unittest.TestCase):
    def test_privacy_calls_the_switch(self):
        ha = HA()
        self.assertIn("lens is covered", d.handle("privacy", {"on": True}, ha))
        self.assertEqual(ha.calls[-1], ("switch", "turn_on", {"entity_id": d.PRIVACY}))
        self.assertIn("watching again", d.handle("privacy", {"on": False}, ha))
        self.assertEqual(ha.calls[-1][1], "turn_off")

    def test_privacy_failure_is_spoken(self):
        class Bad(HA):
            def service(self, *a):
                raise OSError("down")
        self.assertIn("did not answer", d.handle("privacy", {"on": True}, Bad()))


class DogAnswers(unittest.TestCase):
    """The existing dog.* answers, fed by the dog-camera service's status (no bed, no activity, no brightness)."""

    def st(self, visible):
        return {"paused": False, "camera_ok": True, "dark": False,
                "state": {"dog_visible": visible, "activity": "", "region": "", "last_seen": ""}, "bed": {}, "regions": {}}

    def test_where(self):
        self.assertEqual(voice_commands.dog_reply("dog.where", self.st(True), time.time()), "The dog is in view.")
        self.assertIn("I do not see the dog", voice_commands.dog_reply("dog.where", self.st(False), time.time()))

    def test_dark_without_a_brightness_number(self):
        self.assertEqual(voice_commands.dog_reply("dog.dark", self.st(False), time.time()), "The camera can see fine.")
        self.assertEqual(voice_commands.dog_reply("dog.dark", dict(self.st(False), luma=90), time.time()), "The camera can see fine. Brightness 90 out of 255.")


if __name__ == "__main__":
    unittest.main()
