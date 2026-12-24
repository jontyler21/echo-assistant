#!/usr/bin/env python3
"""Autoplay of the top result: gates, fail-closed paths, replies. No TV, no adb. Run: python3 test_tv_play.py"""
import types
import unittest

import echo_ocr
import echo_tv
import echo_tv_play as P
import echo_tv_screen


class FakeScreen:
    on_results = False

    def __init__(self, texts=(), plays=((True, None),), stop=True):
        self.texts, self.plays, self.stop = list(texts), list(plays), stop

    def sleep(self, s): pass
    def read_text(self): return self.texts.pop(0) if self.texts else ""
    def stop_app(self, pkg): return self.stop
    def wait_picker(self, app): return False

    def wait_text(self, pattern, tries=8):
        import re
        t = self.texts.pop(0) if self.texts else ""
        return t if re.search(pattern, t, re.I) else None

    def playing(self, pkg, tries=8):
        return self.plays.pop(0) if self.plays else (False, None)


def run(app, query, screen):
    keys = []
    return P.play_top(app, query, screen, keys.append), keys


class PlayTop(unittest.TestCase):
    def test_prime_plays(self):
        res, keys = run("prime", "Reacher", FakeScreen(["Top results", "Resume S1 E1 Included with Prime"]))
        self.assertEqual(res, (True, None))
        self.assertEqual(keys, ["DPAD_RIGHT"] * 6 + ["DPAD_DOWN", "DPAD_CENTER", "DPAD_CENTER"])

    def test_prime_never_presses_on_a_paid_page(self):
        for page in ("Play trailer Rent HD $3.99", "Watch now Subscribe to Paramount+", "Play Start your free trial", "Buy movie Play"):
            res, keys = run("prime", "x", FakeScreen(["Top results", page]))
            self.assertFalse(res[0], page)
            self.assertEqual(keys.count("DPAD_CENTER"), 1, page)  # opened the title, nothing after

    def test_no_keys_without_the_results_screen(self):
        for app in P.APPS:
            res, keys = run(app, "bluey", FakeScreen(["Who's watching?"] * 2))
            self.assertEqual((res[0], keys), (False, []), app)

    def test_disney_needs_the_title_page(self):
        res, keys = run("disney", "Bluey", FakeScreen(["Bluey Minisodes", "something else"]))
        self.assertEqual((res[0], keys.count("DPAD_CENTER")), (False, 1))
        res, keys = run("disney", "Bluey", FakeScreen(["Bluey Minisodes", "PLAY TRAILER DETAILS"], [(True, "Bluey")]))
        self.assertEqual((res, keys.count("DPAD_CENTER")), ((True, "Bluey"), 2))

    def test_youtube_profile_then_video(self):
        s = FakeScreen(["Goals & Gourmet @exampleprofile Add account", "Search results for lofi"], [(True, "Lofi")])
        res, keys = run("youtube", "lofi", s)
        self.assertEqual((res, keys), ((True, "Lofi"), ["DPAD_CENTER", "DPAD_CENTER"]))

    def test_youtube_skips_a_sponsored_result(self):
        r, ad = "Search results for lofi", "Sponsored Press and hold for ad options"
        res, keys = run("youtube", "lofi", FakeScreen([r + " " + ad, r + " Mix"], [(True, "Mix")]))
        self.assertEqual((res, keys), ((True, "Mix"), ["DPAD_RIGHT", "DPAD_CENTER"]))

    def test_youtube_all_ads_plays_nothing(self):
        r, ad = "Search results for lofi", "Press and hold for ad options"
        res, keys = run("youtube", "lofi", FakeScreen([r + " " + ad, r + " " + ad, r + " " + ad]))
        self.assertEqual((res[0], keys), (False, ["DPAD_RIGHT", "DPAD_RIGHT"]))

    def test_prime_skips_the_second_results_read(self):
        s = FakeScreen(["Resume S1 E1 Included with Prime"])
        s.on_results = True
        self.assertTrue(run("prime", "x", s)[0][0])

    def test_looking_for_only_when_it_will_try_to_play(self):
        tv = types.SimpleNamespace(screen=object())
        say = lambda t: echo_tv.looking_for(tv, *echo_tv.match_tv(t))  # noqa: E731
        self.assertEqual(say("play bluey on disney plus"), "Looking for bluey.")
        for t in ("search for bluey on disney plus", "play espn on youtube tv", "open disney plus"):
            self.assertIsNone(say(t), t)

    def test_youtube_other_profile_highlighted(self):
        res, keys = run("youtube", "lofi", FakeScreen(["Bob2011 @bob Add account"] * 2))
        self.assertEqual((res[0], keys), (False, []))

    def test_spotify_song_result_is_not_paused_again(self):
        res, keys = run("spotify", "x", FakeScreen(["Top Results"], [(True, "Song")]))
        self.assertEqual((res, keys.count("DPAD_CENTER")), ((True, "Song"), 1))

    def test_spotify_artist_page_second_ok(self):
        res, keys = run("spotify", "x", FakeScreen(["Top Results", "Popular Follow"], [(False, None), (True, "Song")]))
        self.assertEqual((res, keys.count("DPAD_CENTER")), ((True, "Song"), 2))


class Screen(unittest.TestCase):
    def screen(self, out):
        return echo_tv_screen.Screen(run=lambda *a, **k: types.SimpleNamespace(stdout=out, returncode=0), sleep=lambda s: None)

    def test_playing_reads_only_that_package(self):
        dump = (b"package=a.b\n state=PlaybackState {state=2, position=0}\n description=Old, x\n"
                b"package=c.d\n state=PlaybackState {state=3, position=0}\n description=Bluey, null, null\n")
        self.assertEqual(self.screen(dump).playing("c.d", tries=1), (True, "Bluey"))
        self.assertEqual(self.screen(dump).playing("a.b", tries=1), (False, None))

    def test_read_text_sends_the_gzipped_capture_to_the_ocr(self):
        got = []
        ocr = types.SimpleNamespace(read=lambda png: got.append(png) or "REACHER\n Play S4 E1")
        s = echo_tv_screen.Screen(run=lambda *a, **k: types.SimpleNamespace(stdout=b"log line\n\x1f\x8b\x08data", returncode=0), ocr=ocr)
        self.assertEqual((s.read_text(), got), ("REACHER Play S4 E1", [b"\x1f\x8b\x08data"]))

    def test_paid_words_with_a_lost_space(self):
        for page in ("Play RentHD", "Play BuyMovie", "Play freetrial", "Play Subscribeto Max"):
            self.assertFalse(P.safe_to_play_prime(page), page)
        self.assertTrue(P.safe_to_play_prime("Resume S1 E1 Included with Prime current parent"))

    def test_ocr_failures_read_empty(self):
        for cmd in (["false"], ["sleep", "5"], ["echo", "not json"], ["/nonexistent"]):
            ocr = echo_ocr.OCR(cmd=cmd, timeout=0.5)
            self.assertEqual(ocr.read(b"x"), "", cmd)
            ocr.close()

    def test_raw_screencap_header(self):
        import struct, echo_ocr_worker as W
        px = b"\x10\x20\x30\xff" * (1280 * 720)
        for head in (struct.pack("<IIII", 1280, 720, 1, 1), struct.pack("<III", 1280, 720, 1)):
            for before, after in ((b"log line\n", b""), (b"", b"log text after the image\n" * 3), (b"", b"")):
                self.assertEqual(W.raw_pixels(before + head + px + after), (1280, 720, px))
        with self.assertRaises(ValueError):
            W.raw_pixels(b"junk")

    def test_protected_screen_reads_empty(self):
        self.assertEqual(self.screen(b"no png here").read_text(), "")


class Replies(unittest.TestCase):
    def reply(self, text, screen):
        ha = types.SimpleNamespace(calls=[], state=lambda e: {"state": "on", "attributes": {}})
        ha.service = lambda *a: ha.calls.append(a)
        intent, args = echo_tv.match_tv(text)
        return echo_tv.TV(ha, sleep=lambda s: None, screen=screen).handle(intent, args), ha.calls

    def test_play_says_playing_only_when_confirmed(self):
        r, _ = self.reply("play bluey on disney plus", FakeScreen(["bluey", "DETAILS"], [(True, "Bluey")]))
        self.assertEqual(r, "Playing Bluey on Disney Plus.")
        r, _ = self.reply("play bluey on disney plus", FakeScreen(["bluey", "DETAILS"], [(False, None)]))
        self.assertEqual(r, "I searched Disney Plus for bluey but could not start it.")

    def test_search_for_does_not_play(self):
        r, calls = self.reply("search for bluey on disney plus", FakeScreen(["bluey", "DETAILS"]))
        self.assertTrue(r.startswith("Searching Disney Plus for bluey."))
        self.assertFalse([c for c in calls if c[1] == "send_command"])

    def test_unsupported_app_says_so_and_presses_nothing(self):
        r, calls = self.reply("play sportscenter on youtube tv", FakeScreen())
        self.assertEqual(r, "I can't start YouTube TV by voice yet. I searched it for sportscenter.")
        self.assertFalse([c for c in calls if c[1] == "send_command"])

    def test_adb_down_falls_back_to_search(self):
        r, calls = self.reply("play bluey on disney plus", FakeScreen(stop=False))
        self.assertTrue(r.startswith("I searched Disney Plus for bluey but could not start it."))
        self.assertFalse([c for c in calls if c[1] == "send_command"])


class Screensaver(unittest.TestCase):
    def calls(self, activity, text="open disney plus"):
        ha = types.SimpleNamespace(calls=[], state=lambda e: {"state": "on", "attributes": {"current_activity": activity}})
        ha.service = lambda d, s, data: ha.calls.append(data.get("command") or data.get("activity"))
        echo_tv.TV(ha, sleep=lambda s: None).handle(*echo_tv.match_tv(text))
        return ha.calls

    def test_home_before_the_launch_only_under_the_screensaver(self):
        self.assertEqual(self.calls(echo_tv.SCREENSAVER_APP), ["HOME", "https://www.disneyplus.com"])
        self.assertEqual(self.calls("com.spocky.projengmenu"), ["https://www.disneyplus.com"])


if __name__ == "__main__":
    unittest.main()
