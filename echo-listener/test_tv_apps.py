#!/usr/bin/env python3
"""Tests for the TV app open/search voice commands. Run: python3 test_tv_apps.py (fake HA, no network)"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_tv as et  # noqa: E402

T = [et.TCL]


class HA:
    def __init__(self, st="on", app="x"):
        self.st, self.app, self.calls = st, app, []

    def state(self, ent):
        return {"state": self.st, "attributes": {"current_activity": self.app}}

    def service(self, d, s, data, response=False):
        self.calls.append((s, data.get("activity") or data.get("command")))
        a = data.get("activity", "")
        if "apple" in a and self.app != "stuck":
            self.app = "com.apple.atve.androidtv.appletv"


def run(text, ha, verify=False):
    i, a = et.match_tv(text)
    return et.TV(ha, sleep=lambda s: None, wol=lambda m: None, verify=verify).handle(i, a)


class Match(unittest.TestCase):
    def test_open(self):
        for s, app in [("open Netflix", "netflix"), ("Open Prime Video.", "prime"), ("launch Amazon Prime", "prime"),
                       ("open Disney Plus", "disney"), ("open Disney+ on the TV", "disney"), ("put on Peacock", "peacock"),
                       ("open Apple TV", "appletv"), ("open YouTube on the TV", "youtube"), ("open Spotify on the TV", "spotify"),
                       ("open Netflix on the T V", "netflix")]:
            self.assertEqual(et.match_tv(s), ("tv.open", {"targets": T, "app": app}), s)

    def test_search(self):
        for s, app, q in [("play Bluey on Disney Plus", "disney", "bluey"), ("watch Reacher on Prime", "prime", "reacher"),
                          ("put on ESPN on YouTube TV", "yttv", "espn"), ("search YouTube for lofi", "youtube", "lofi"),
                          ("play Ted Lasso on Apple TV on the TV", "appletv", "ted lasso"),
                          ("find The Office on Peacock", "peacock", "the office"),
                          ("play Fleetwood Mac on Spotify on the TV", "spotify", "fleetwood mac")]:
            play = s.startswith(("play", "watch", "put on"))  # those verbs also start playback
            self.assertEqual(et.match_tv(s), ("tv.search", {"targets": T, "app": app, "query": q, "play": play}), s)

    def test_echo_music_and_old_routes_untouched(self):
        for s in ("open Spotify", "play Fleetwood Mac", "play Fleetwood Mac on Spotify", "play the office",
                  "open Claude", "open YouTube", "put on some music", "is Netflix on the TV"):
            self.assertEqual(et.match_tv(s), (None, {}), s)
        self.assertEqual(et.match_tv("open YouTube TV")[0], "tv.youtube")

    def test_ok(self):
        for s in ("TV okay", "TV, OK.", "TV select", "select on the TV"):
            self.assertEqual(et.match_tv(s), ("tv.key", {"targets": T, "key": "DPAD_CENTER"}), s)


class Handle(unittest.TestCase):
    def test_open(self):
        ha = HA()
        self.assertEqual(run("open Netflix", ha), "Opening Netflix. If it asks who is watching, say TV okay.")
        self.assertEqual(ha.calls, [("turn_on", "https://www.netflix.com/browse")])

    def test_search_links_are_encoded(self):
        ha = HA()
        self.assertEqual(run("play law and order on Prime", ha),
                         "Searching Prime Video for law and order. If it asks who is watching, say TV okay.")
        self.assertEqual(ha.calls, [("turn_on", "https://app.primevideo.com/search?phrase=law%20and%20order")])
        ha = HA()
        run("play Fleetwood Mac on Spotify on the TV", ha)
        self.assertEqual(ha.calls, [("turn_on", "spotify:search:fleetwood%20mac")])

    def test_unsupported_search_opens_and_says_so(self):
        for s, name in (("play Dig on Peacock", "Peacock"), ("play Dark on Netflix", "Netflix")):
            ha = HA()
            self.assertTrue(run(s, ha).startswith(f"I can't search {name} by voice yet. I opened it."), s)
            self.assertEqual(len(ha.calls), 1)

    def test_apple_types_after_app_is_front(self):
        ha = HA()
        self.assertEqual(run("play Ted Lasso on Apple TV", ha), "Searching Apple TV for ted lasso.")
        self.assertEqual([c[1] for c in ha.calls],
                         ["HOME", "https://tv.apple.com/search?term=ted%20lasso", "text:ted lasso"])

    def test_apple_never_types_into_another_app(self):
        ha = HA(app="stuck")
        self.assertEqual(run("play Ted Lasso on Apple TV", ha), "Sorry, I could not search Apple TV.")
        self.assertFalse([c for c in ha.calls if str(c[1]).startswith("text:")])

    def test_wakes_first_and_stops_if_it_does_not_wake(self):
        ha = HA(st="off")
        self.assertEqual(run("open Netflix", ha, verify=True), "The TV did not wake.")
        self.assertNotIn(("turn_on", "https://www.netflix.com/browse"), ha.calls)

    def test_ok_does_not_wake_a_sleeping_tv(self):
        ha = HA(st="off")
        self.assertEqual(run("TV okay", ha), "The TV is off.")
        self.assertEqual(ha.calls, [])


if __name__ == "__main__":
    unittest.main()
