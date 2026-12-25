#!/usr/bin/env python3
"""Tests for echo_tv_hush with a fake TV. Run: python3 test_tv_hush.py"""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_tv
import echo_tv_hush as h

YTTV = "com.google.android.youtube.tvunplugged"


def dump(state):   # the shape the TCL prints
    return (f"      package={YTTV}\n      state=PlaybackState {{state={state}, position=1, speed=1.0}}\n"
            "      package=com.netflix.ninja\n      active=false\n"
            "      package=com.android.bluetooth\n      state=PlaybackState {state=7, position=0}\n")


class FakeTV:
    def __init__(self, state=3, front=YTTV):
        self.state, self.front, self.keys, self.fail = state, front, [], False

    def run(self, cmd, **kw):
        if self.fail:
            raise subprocess.TimeoutExpired(cmd, 5)
        args, out = cmd[4:], ""
        if args[:2] == ["dumpsys", "media_session"]:
            out = dump(self.state)
        elif args[:2] == ["dumpsys", "window"]:
            out = f"  mCurrentFocus=Window{{1 u0 {self.front}/x.Main}}\n"
        elif args[:2] == ["input", "keyevent"]:
            self.keys.append(args[2])
            self.state = 2 if args[2] == h.PAUSE else 3
        return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")


class Hush(unittest.TestCase):
    def make(self, **kw):
        tv = FakeTV(**kw)
        return tv, h.TVHush(serial="x", run=tv.run)

    def test_playing_is_paused_then_resumed(self):
        tv, q = self.make()
        q.on_wake().join()
        self.assertEqual(tv.keys, [h.PAUSE])
        q.on_done("what time is it").join()
        self.assertEqual(tv.keys, [h.PAUSE, h.PLAY])

    def test_a_cut_reply_keeps_it_paused_until_the_next_command_is_over(self):
        for first, keys in (("what time is it", [h.PAUSE, h.PLAY]), ("pause", [h.PAUSE])):
            tv, q = self.make()
            q.on_wake().join()
            q.on_hold(first)
            q.on_wake().join()
            self.assertEqual(tv.keys, [h.PAUSE])
            q.on_done("how is the weather").join()
            self.assertEqual(tv.keys, keys)

    def test_nothing_playing_nothing_sent(self):
        tv, q = self.make(state=2)
        q.on_wake().join()
        q.on_done(None).join()
        self.assertEqual(tv.keys, [])

    def test_false_wake_resumes(self):
        tv, q = self.make()
        q.on_wake().join()
        q.on_done(None).join()
        self.assertEqual(tv.keys, [h.PAUSE, h.PLAY])

    def test_remote_took_over(self):
        for change in ({"front": "com.spocky.projengmenu"}, {"state": 3}, {"state": 1}):
            tv, q = self.make()
            q.on_wake().join()
            for k, v in change.items():
                setattr(tv, k, v)
            q.on_done("hello").join()
            self.assertEqual(tv.keys, [h.PAUSE], change)

    def test_stop_keeps_it_paused(self):
        tv, q = self.make()
        q.on_wake().join()
        q.on_done("Pause.").join()
        self.assertEqual(tv.keys, [h.PAUSE])

    def say(self, text):
        tv, q = self.make()
        q.on_wake().join()
        intent, args = echo_tv.match_tv(text)
        self.assertIsNotNone(intent, text)
        reply = q.tv_command(text, intent, args, echo_tv.TCL)
        q.on_done(text).join()
        return tv.keys, reply

    def test_tv_commands(self):
        self.assertEqual(self.say("pause the TV"), ([h.PAUSE], "Paused."))
        self.assertEqual(self.say("resume the TV"), ([h.PAUSE, h.PLAY], "Resumed."))
        self.assertEqual(self.say("turn up the TV"), ([h.PAUSE, h.PLAY], None))
        self.assertEqual(self.say("turn off the TV"), ([h.PAUSE], None))
        self.assertEqual(self.say("open Netflix on the TV"), ([h.PAUSE], None))

    def test_command_for_the_other_tv_still_resumes(self):
        tv, q = self.make()
        q.on_wake().join()
        self.assertIsNone(q.tv_command("x", "tv.power_off", {"targets": [echo_tv.ONN]}, echo_tv.TCL))
        q.on_done("x").join()
        self.assertEqual(tv.keys, [h.PAUSE, h.PLAY])

    def test_unreachable_tv_is_quiet(self):
        tv, q = self.make()
        tv.fail = True
        q.on_wake().join()
        q.on_done("hi").join()
        self.assertEqual(tv.keys, [])

    def test_kill_switch(self):
        tv, q = self.make()
        os.environ["ECHO_TV_HUSH"] = "off"
        self.addCleanup(os.environ.pop, "ECHO_TV_HUSH")
        self.assertIsNone(q.on_wake())
        q.on_done("hi").join()
        self.assertEqual(tv.keys, [])


if __name__ == "__main__":
    unittest.main()
