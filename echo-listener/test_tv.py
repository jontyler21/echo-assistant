#!/usr/bin/env python3
"""Tests for echo_tv.py. Run: python3 test_tv.py (fake HA, no network)"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_tv as et  # noqa: E402
import voice_commands as vc  # noqa: E402

T, O, B = [et.TCL], [et.ONN], [et.TCL, et.ONN]


class Fake:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def state(self, ent):
        self.n_state = getattr(self, "n_state", 0) + 1
        ok = self.n_state > getattr(self, "ok_after", 0)
        if getattr(self, "read_fail", False):
            raise RuntimeError("read failed")
        if ent in getattr(self, "states", {}):
            return {"state": self.states[ent], "attributes": {}}
        return {"state": "on", "attributes": {"current_activity": et.YT_APP if ok else "com.google.android.tvlauncher"}}

    def service(self, d, s, data, response=False):
        if self.fail:
            raise RuntimeError("down")
        self.calls.append((d, s, data))


class T_(unittest.TestCase):
    def m(self, s):
        return et.match_tv(s)

    def test_power(self):
        for s, i, tg in [("turn on the TV", "tv.power_on", T), ("Turn the TV on.", "tv.power_on", T),
                         ("turn off the tv", "tv.power_off", T), ("switch off the TV please", "tv.power_off", T),
                         ("turn on the onn box", "tv.power_on", O), ("turn off the Google TV box", "tv.power_off", O),
                         ("turn on the streaming box", "tv.power_on", O), ("turn off all the TVs", "tv.power_off", B),
                         ("turn on both TVs", "tv.power_on", B), ("turn on the TV and the onn box", "tv.power_on", B),
                         ("turn off the TCL", "tv.power_off", T)]:
            self.assertEqual(self.m(s), (i, {"targets": tg}), s)

    def test_youtube(self):
        for s, tg in [("open YouTube TV", T), ("watch YouTube TV", T), ("put on YouTube TV", T), ("open you tube tv please", T),
                      ("turn on the TV and go to YouTube TV", T), ("turn on the TV to YouTube TV", T),
                      ("open YouTube TV on the onn box", O), ("open YouTube TV on the Google TV box", O),
                      ("turn on the streaming box and open YouTube TV", O), ("open YouTube TV on all TVs", B),
                      ("open YouTube TV on the TV and the onn box", B), ("Open YouTube TV on the TV.", T)]:
            self.assertEqual(self.m(s), ("tv.youtube", {"targets": tg}), s)

    def test_keys(self):
        for s, k, tg in [("pause the TV", "MEDIA_PLAY_PAUSE", T), ("resume the onn box", "MEDIA_PLAY_PAUSE", O),
                         ("mute the TV", "MUTE", T), ("turn up the TV", "VOLUME_UP", T), ("TV volume up", "VOLUME_UP", T),
                         ("turn the TV down", "VOLUME_DOWN", T), ("lower the TV volume", "VOLUME_DOWN", T),
                         ("TV home", "HOME", T), ("send the onn box to the home screen", "HOME", O), ("go home on the TV", None, None)]:
            if k is None:
                self.assertEqual(self.m(s)[0], None, s)
            else:
                self.assertEqual(self.m(s), ("tv.key", {"targets": tg, "key": k}), s)

    def test_tv_spelling(self):
        for s, i in [("turn on the T.V.", "tv.power_on"), ("turn the T V on", "tv.power_on"), ("turn on the T. V.", "tv.power_on"),
                     ("turn on the T V", "tv.power_on"), ("Jarvis turn the T V off", "tv.power_off"), ("open YouTube TV", "tv.youtube"),
                     ("turn on the tee vee", "tv.power_on"), ("turn on the teevee", "tv.power_on")]:
            self.assertEqual(self.m(s)[0], i, s)
        self.assertEqual(self.m("mute the T V")[0], self.m("mute the TV")[0])
        self.assertEqual(self.m("volume up on the T V")[0], self.m("volume up on the TV")[0])
        self.assertIsNotNone(self.m("mute the T V")[0])
        self.assertEqual(self.m("turn up the T V")[0], "tv.key")
        for s in ["put the t shirt on the v neck rack", "the t and the v are letters", "t shirt v neck"]:
            self.assertEqual(self.m(s), (None, {}), s)

    def test_chatter_ignored(self):
        for s in ["the TV is too loud", "is the TV on", "what is on TV", "turn on the lights", "turn on the TV in the bedroom",
                  "I want to watch TV", "turn off the light", "open YouTube", "play some music", "what's on YouTube TV",
                  "pause", "mute", "volume up", "turn it up", "turn off the music", "turn on the TV tomorrow",
                  "the TV turned on by itself", "", "tv", "open spotify", "play youtube tv commercials"]:
            self.assertEqual(self.m(s), (None, {}), s)

    def test_voice_commands_does_not_claim(self):
        for s in ["turn on the TV", "open YouTube TV", "turn off the onn box", "TV volume up", "pause the TV"]:
            self.assertEqual(vc.match(s)[0], None, s)

    def test_calls(self):
        f = Fake()
        tv = et.TV(f, sleep=lambda x: None)
        self.assertEqual(tv.handle("tv.power_on", {"targets": T}), "Okay.")
        tv.handle("tv.power_off", {"targets": O})
        tv.handle("tv.youtube", {"targets": T})
        tv.handle("tv.key", {"targets": T, "key": "MUTE"})
        self.assertEqual(f.calls, [
            ("remote", "turn_on", {"entity_id": et.TCL}), ("remote", "turn_off", {"entity_id": et.ONN}),
            ("remote", "turn_on", {"entity_id": et.TCL, "activity": "https://tv.youtube.com"}),
            ("remote", "send_command", {"entity_id": et.TCL, "command": "MUTE"})])

    def test_onn_youtube_keys(self):
        f = Fake()
        et.TV(f, sleep=lambda x: None).handle("tv.youtube", {"targets": B})
        self.assertEqual(f.calls[0], ("remote", "turn_on", {"entity_id": et.TCL, "activity": "https://tv.youtube.com"}))
        keys = [c[2]["command"] for c in f.calls if c[1] == "send_command"]
        self.assertEqual(keys, ["HOME", "HOME", "DPAD_DOWN", "DPAD_DOWN", "DPAD_DOWN", "DPAD_RIGHT", "DPAD_CENTER"])
        self.assertTrue(all(c[2]["entity_id"] == et.ONN for c in f.calls[1:]))
        self.assertFalse(any(c[2].get("activity") for c in f.calls[1:]))

    def test_onn_retry_then_ok(self):
        f = Fake()
        f.ok_after = 3  # first attempt's 3 polls fail, second succeeds
        r = et.TV(f, sleep=lambda x: None).handle("tv.youtube", {"targets": O})
        self.assertEqual(r, "Okay.")
        self.assertEqual(len([c for c in f.calls if c[1] == "send_command"]), 14)

    def test_onn_gives_up(self):
        f = Fake()
        f.ok_after = 99
        r = et.TV(f, sleep=lambda x: None).handle("tv.youtube", {"targets": O})
        self.assertEqual(r, "Sorry, I could not open YouTube TV on the Google TV box.")
        self.assertEqual(len([c for c in f.calls if c[1] == "send_command"]), 14)

    def test_env_keys(self):
        os.environ["ECHO_ONN_YT_KEYS"] = "home, dpad_down,DPAD_CENTER"
        try:
            f = Fake()
            et.TV(f, sleep=lambda x: None).handle("tv.youtube", {"targets": O})
            self.assertEqual([c[2]["command"] for c in f.calls if c[1] == "send_command"], ["HOME", "DPAD_DOWN", "DPAD_CENTER"])
        finally:
            del os.environ["ECHO_ONN_YT_KEYS"]

    def test_failure_raises(self):
        with self.assertRaises(RuntimeError):
            et.TV(Fake(fail=True)).handle("tv.power_on", {"targets": T})

    def test_no_old_cast(self):
        self.assertNotIn("media_player", open(os.path.join(HERE, "echo_tv.py")).read().split('"""', 2)[2])


class WakeGuard(unittest.TestCase):
    def run_key(self, key, targets, states=None, read_fail=False):
        f = Fake()
        f.states, f.read_fail = states or {}, read_fail
        r = et.TV(f, sleep=lambda x: None).handle("tv.key", {"targets": targets, "key": key})
        return r, [c[2] for c in f.calls]

    def test_off_tv_untouched_and_told(self):
        for st in ("off", "standby", "unavailable"):
            for key in ("VOLUME_UP", "VOLUME_DOWN", "MUTE", "MEDIA_PLAY_PAUSE"):
                self.assertEqual(self.run_key(key, T, {et.TCL: st}), ("The TV is off.", []), (st, key))
                self.assertEqual(self.run_key(key, O, {et.ONN: st}), ("The Google TV box is off.", []), (st, key))

    def test_on_tv_gets_key(self):
        r, calls = self.run_key("VOLUME_UP", O, {et.ONN: "on"})
        self.assertEqual((r, calls), ("Okay.", [{"entity_id": et.ONN, "command": "VOLUME_UP"}]))

    def test_home_wakes(self):
        r, calls = self.run_key("HOME", O, {et.ONN: "off"})
        self.assertEqual((r, len(calls)), ("Okay.", 1))

    def test_turn_on_and_youtube_wake(self):
        f = Fake()
        f.states = {et.TCL: "off", et.ONN: "off"}
        tv = et.TV(f, sleep=lambda x: None)
        self.assertEqual(tv.handle("tv.power_on", {"targets": B}), "Okay.")
        tv.handle("tv.youtube", {"targets": T})
        self.assertEqual([c[1] for c in f.calls], ["turn_on", "turn_on", "turn_on"])

    def test_both_skips_off_ones_and_says_which(self):
        r, calls = self.run_key("VOLUME_UP", B, {et.TCL: "on", et.ONN: "off"})
        self.assertEqual((r, [c["entity_id"] for c in calls]), ("Okay. The Google TV box is off.", [et.TCL]))
        r, calls = self.run_key("MUTE", B, {et.TCL: "off", et.ONN: "unavailable"})
        self.assertEqual((r, calls), ("The TV and the Google TV box are off.", []))

    def test_read_failure_fails_closed(self):
        r, calls = self.run_key("VOLUME_UP", T, read_fail=True)
        self.assertEqual((r, calls), ("I can't reach the TV.", []))
        r, calls = self.run_key("HOME", T, read_fail=True)
        self.assertEqual((r, len(calls)), ("Okay.", 1))


if __name__ == "__main__":
    unittest.main()
