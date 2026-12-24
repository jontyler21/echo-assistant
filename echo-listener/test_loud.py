#!/usr/bin/env python3
"""Tests for echo_loud. Run: python3 test_loud.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_loud as L


class Match(unittest.TestCase):
    def test_on_off(self):
        for t in ("keep the TV volume steady", "turn on the volume guard", "guard the TV volume", "turn down the loud commercials",
                  "Hey Jarvis, start the loudness guard"):
            self.assertEqual(L.match(t)[0], "on", t)
        for t in ("stop guarding the volume", "turn off the volume guard", "stop keeping the volume steady"):
            self.assertEqual(L.match(t)[0], "off", t)
        for t in ("turn up the TV", "turn the volume down", "mute the tv", "what is the volume", "guard the door"):
            self.assertEqual(L.match(t), (None, None), t)


class Guarding(unittest.TestCase):
    def setUp(self):
        self.t, self.presses, self.tv = [1000.0], [], [True]
        self.g = L.Guard(press=self.presses.append, tv_on=lambda: self.tv[0], floor=lambda: 50.0, clock=lambda: self.t[0])
        self.g.start()

    def run_levels(self, levels):
        for v in levels:
            self.t[0] += 1
            self.g.second(v)

    def test_off_until_asked(self):
        g = L.Guard(press=self.presses.append, tv_on=lambda: True)
        for _ in range(10):
            g.feed(5000)
        self.assertEqual(self.presses, [])

    def test_a_loud_commercial_is_cut_then_restored(self):
        self.run_levels([400] * 10)                      # the programme
        self.run_levels([1000, 1000])                    # commercial: two loud seconds
        self.assertEqual(self.presses, [-2])
        self.run_levels([620] * 6)                       # still loud-ish (x1.55) but under the jump: no second cut
        self.assertEqual(self.presses, [-2])
        self.run_levels([200] * 6)                       # programme back, now quieter because of the cut
        self.assertEqual(self.presses, [-2, 1])
        self.run_levels([210] * 14)
        self.assertEqual(self.presses, [-2, 1, 1])      # one step at a time, never above where it started
        self.run_levels([300] * 30)
        self.assertEqual(self.presses.count(1), 2)

    def test_one_loud_second_is_ignored(self):
        self.run_levels([400] * 10 + [1500] + [400] * 5)
        self.assertEqual(self.presses, [])

    def test_never_more_than_the_limit_and_it_gives_in(self):
        self.run_levels([400] * 10)
        self.run_levels([1500] * 60)                     # someone turned it up, or a very loud scene
        self.assertLessEqual(-sum(p for p in self.presses if p < 0), L.MAX_CUT)
        self.assertGreaterEqual(len(self.presses), 1)
        n = len(self.presses)
        self.run_levels([1500] * 10)                     # accepted as the new normal: no more cuts
        self.assertEqual(len(self.presses), n)

    def test_quiet_room_and_tv_off(self):
        self.run_levels([40] * 10)                       # nothing audible: nothing learned, nothing pressed
        self.assertIsNone(self.g.base)
        self.run_levels([400] * 5)
        self.tv[0] = False
        self.run_levels([1500] * 3)
        self.assertEqual((self.g.on, self.presses), (False, []))

    def test_switches_itself_off(self):
        self.t[0] += L.GUARD_HOURS * 3600 + 1
        self.g.second(500)
        self.assertFalse(self.g.on)

    def test_feed_builds_seconds_from_chunks(self):
        for _ in range(13):                              # just over a second of 80 ms chunks
            self.g.feed(400)
        self.assertEqual(self.g.base, 400.0)


if __name__ == "__main__":
    unittest.main()
