#!/usr/bin/env python3
"""Tests for echo_tv_screen.py and its use in echo_tv.py. Run: python3 test_tv_screen.py (no TV, no adb, no network)"""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_tv as et  # noqa: E402
import echo_tv_screen as sc  # noqa: E402

XML = open(os.path.join(HERE, "testdata", "disney_picker_synthetic.xml")).read()
_TMP = tempfile.TemporaryDirectory()
sc.REFS = _TMP.name
REF = os.path.join(sc.REFS, "prime_picker.png")
# a made-up picker: three grey rows and a ring round the third, 600x660 like the real crop
subprocess.run(["magick", "-size", "600x660", "xc:#04122a", "-fill", "#5a7080", "-draw", "circle 195,100 195,50", "-draw", "circle 195,235 195,185",
                "-fill", "#0a8050", "-stroke", "white", "-strokewidth", "6", "-draw", "circle 195,405 195,330", REF], check=True)


def img(*draw):
    """A 1920x1080 PNG: the saved picker pasted top left on black, then optional magick drawing args."""
    return subprocess.run(["magick", "-size", "1920x1080", "xc:black", REF, "-geometry", "+0+0", "-composite", *draw, "png:-"],
                          capture_output=True, check=True).stdout


class Detect(unittest.TestCase):
    def test_disney_right_profile_focused(self):
        self.assertTrue(sc.disney_picker(XML))

    def test_disney_other_item_focused_or_not_a_picker(self):
        moved = XML.replace('focused="true"', 'focused="false"')
        self.assertFalse(sc.disney_picker(moved))
        other = moved.replace('content-desc="Add Profile"', 'content-desc="Add Profile" x="1"')
        self.assertFalse(sc.disney_picker(other))
        self.assertFalse(sc.disney_picker(XML.replace("Who's watching?", "Search").replace("Who&apos;s watching?", "Search")))
        for junk in ("", "ERROR", "<hierarchy/>"):
            self.assertFalse(sc.disney_picker(junk))

    def test_prime_match_and_mismatch(self):
        self.assertTrue(sc.prime_picker(img()))
        # focus ring somewhere else: blank out the T row and draw a ring on the row above
        moved = img("-fill", "#04122a", "-draw", "rectangle 0,330 600,480",
                    "-fill", "none", "-stroke", "white", "-strokewidth", "6", "-draw", "circle 195,235 195,160")
        self.assertFalse(sc.prime_picker(moved))
        black = subprocess.run(["magick", "-size", "1920x1080", "xc:black", "png:-"], capture_output=True, check=True).stdout
        for bad in (black, b"", b"not a png"):
            self.assertFalse(sc.prime_picker(bad))


class Screen(unittest.TestCase):
    def make(self, xmls):
        calls, seq = [], list(xmls)

        def run(args, **kw):
            calls.append(args)
            out = b""
            if "cat" in args:
                out = (seq.pop(0) if len(seq) > 1 else seq[0]).encode()
            return subprocess.CompletedProcess(args, 0, out, b"")
        return sc.Screen(run=run, sleep=lambda s: None), calls

    def test_waits_until_the_picker_shows(self):
        s, _ = self.make(["<hierarchy/>", "<hierarchy/>", XML])
        self.assertTrue(s.wait_picker("disney"))

    def test_gives_up(self):
        s, calls = self.make(["<hierarchy/>"])
        self.assertFalse(s.wait_picker("disney"))
        self.assertFalse(any("input" in c for c in calls))  # reading only, never presses

    def test_adb_failure_is_false(self):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired("adb", 1)
        self.assertFalse(sc.Screen(run=boom, sleep=lambda s: None).wait_picker("disney"))
        self.assertFalse(sc.Screen(run=boom, sleep=lambda s: None).wait_picker("netflix"))


class HA:
    def __init__(self, app):
        self.app, self.calls = app, []

    def state(self, ent):
        return {"state": "on", "attributes": {"current_activity": self.app}}

    def service(self, d, s, data, response=False):
        self.calls.append(data.get("activity") or data.get("command"))


class Fake:
    def __init__(self, found):
        self.found, self.asked = found, []

    def stop_app(self, pkg):
        return False  # these tests cover the picker, not playback (test_tv_play.py)

    def wait_picker(self, app):
        self.asked.append(app)
        return self.found


def run(text, ha, screen):
    i, a = et.match_tv(text)
    return et.TV(ha, sleep=lambda s: None, screen=screen).handle(i, a)


class Flow(unittest.TestCase):
    def test_presses_ok_only_on_a_match_in_the_right_app(self):
        for text, key, pkg in (("play Bluey on Disney Plus", "disney", "com.disney.disneyplus"),
                               ("play Reacher on Prime", "prime", "com.amazon.amazonvideo.livingroom")):
            ha, scr = HA(pkg), Fake(True)
            reply = run(text, ha, scr)
            self.assertEqual(ha.calls[-1], "DPAD_CENTER", text)
            self.assertNotIn("TV okay", reply)
            self.assertEqual(scr.asked, [key])

    def test_no_match_or_wrong_app_presses_nothing(self):
        for ha, found in ((HA("com.disney.disneyplus"), False), (HA("com.netflix.ninja"), True)):
            reply = run("play Bluey on Disney Plus", ha, Fake(found))
            self.assertNotIn("DPAD_CENTER", ha.calls)
            self.assertIn("say TV okay", reply)

    def test_open_also_handles_picker(self):
        ha = HA("com.disney.disneyplus")
        self.assertEqual(run("open Disney Plus", ha, Fake(True)), "Opening Disney Plus.")
        self.assertEqual(ha.calls[-1], "DPAD_CENTER")

    def test_other_apps_not_checked(self):
        scr = Fake(True)
        run("play lofi on YouTube", HA("com.google.android.youtube.tv"), scr)
        self.assertEqual(scr.asked, [])


if __name__ == "__main__":
    unittest.main()
