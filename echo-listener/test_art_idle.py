"""Offline tests for idle art mode. No Echo, no network, no real clock: the page, music and busy
probes, the navigation calls and both clocks are fakes.
Run: python3 -I test_art_idle.py"""
import asyncio
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import art_idle  # noqa: E402


class Rig:
    def __init__(self, idle_min=10, hours=(420, 1380), hh=12, mm=0, page="home", music=False, busy=None, enabled=True):
        self.t = 1000.0
        self.day = datetime.datetime(2026, 11, 25, hh, mm)
        self.page_v, self.music_v, self.busy_v = page, music, busy
        self.calls = []
        self.logs = []

        async def show():
            self.calls.append("show")
            self.page_v = "art"

        async def home():
            self.calls.append("home")
            self.page_v = "home"

        self.art = art_idle.ArtIdle(show=show, home=home, busy=lambda: self.busy_v, music=lambda: self.music_v,
                                    page=lambda: self.page_v, log=self.logs.append, clock=lambda: self.t,
                                    wall=lambda: self.day, idle_min=idle_min, hours=hours, enabled=enabled)
        self.art.last = self.t

    def adv(self, minutes):
        self.t += minutes * 60
        self.day += datetime.timedelta(minutes=minutes)

    def tick(self):
        return asyncio.run(self.art.tick())

    def run(self, coro):
        return asyncio.run(coro)


class Timing(unittest.TestCase):
    def test_waits_then_shows(self):
        r = Rig()
        r.adv(9.9)
        self.assertEqual(r.tick(), "wait")
        r.adv(0.2)
        self.assertEqual(r.tick(), "show")
        self.assertEqual(r.calls, ["show"])
        self.assertTrue(r.art.art_on)

    def test_shows_once(self):
        r = Rig()
        r.adv(11)
        r.tick()
        for _ in range(5):
            r.adv(0.5)
            self.assertEqual(r.tick(), "art")
        self.assertEqual(r.calls, ["show"])

    def test_wake_during_probe_does_not_show(self):   # 2026-11-25 stabilize: race between the probes and a wake
        r = Rig()
        r.adv(11)

        def music_then_wake():
            r.t += 0.5                     # the adb call takes time and a wake word lands meanwhile
            r.art.note_activity("wake")
            return False
        r.art.music = music_then_wake
        self.assertEqual(r.tick(), "busy:raced")
        self.assertEqual(r.calls, [])
        self.assertFalse(r.art.art_on)

    def test_busy_during_probe_does_not_show(self):
        r = Rig()
        r.adv(11)

        def page_then_busy():
            r.busy_v = "command"
            return "home"
        r.art.page = page_then_busy
        self.assertEqual(r.tick(), "busy:raced")
        self.assertEqual(r.calls, [])

    def test_zero_is_off(self):
        r = Rig(idle_min=0)
        r.adv(600)
        self.assertEqual(r.tick(), "off")
        self.assertEqual(r.calls, [])

    def test_disabled_flag(self):
        r = Rig(enabled=False)
        r.adv(60)
        self.assertEqual(r.tick(), "off")
        self.assertEqual(r.calls, [])

    def test_custom_minutes(self):
        r = Rig(idle_min=2)
        r.adv(1.9)
        self.assertEqual(r.tick(), "wait")
        r.adv(0.2)
        self.assertEqual(r.tick(), "show")


class Restart(unittest.TestCase):   # 2026-11-30: art shown by the previous listener process, then a restart
    def test_adopts_art_left_by_old_process(self):
        r = Rig(page="art")
        r.adv(11)
        self.assertEqual(r.tick(), "adopt")
        self.assertTrue(r.art.art_on)
        self.assertFalse(r.art.forced)
        self.assertEqual(r.calls, [])                       # no navigation: it is already showing
        r.adv(0.5)
        self.assertEqual(r.tick(), "art")
        r.run(r.art.activity("wake"))                       # a wake now brings the dashboard back
        self.assertEqual(r.calls, ["home"])
        self.assertFalse(r.art.art_on)

    def test_adopted_art_goes_home_at_quiet_hours(self):
        r = Rig(page="art", hh=22, mm=40)
        r.adv(11)
        self.assertEqual(r.tick(), "adopt")
        r.adv(10)
        self.assertEqual(r.tick(), "home:hours")
        self.assertEqual(r.calls, ["home"])

    def test_other_page_still_other(self):
        r = Rig(page="other")
        r.adv(11)
        self.assertEqual(r.tick(), "other")
        self.assertFalse(r.art.art_on)


class QuietHours(unittest.TestCase):
    def test_before_seven_no_art(self):
        r = Rig(hh=6, mm=30)
        r.adv(30)                      # 07:00 exactly: allowed
        self.assertEqual(r.tick(), "show")
        r2 = Rig(hh=6, mm=0)
        r2.adv(20)                     # 06:20
        self.assertEqual(r2.tick(), "hours")
        self.assertEqual(r2.calls, [])

    def test_after_23_no_art(self):
        r = Rig(hh=22, mm=40)
        r.adv(25)                      # 23:05
        self.assertEqual(r.tick(), "hours")
        self.assertEqual(r.calls, [])

    def test_art_ends_at_23(self):
        r = Rig(hh=22, mm=40)
        r.adv(11)                      # 22:51 shows
        self.assertEqual(r.tick(), "show")
        r.adv(10)                      # 23:01
        self.assertEqual(r.tick(), "home:hours")
        self.assertEqual(r.calls, ["show", "home"])
        self.assertFalse(r.art.art_on)

    def test_hours_parse(self):
        self.assertEqual(art_idle.parse_hours("07:00-23:00"), (420, 1380))
        self.assertEqual(art_idle.parse_hours("08:30-21:15"), (510, 1275))
        self.assertEqual(art_idle.parse_hours("junk"), (420, 1380))
        self.assertEqual(art_idle.parse_hours("07:00-07:00"), (420, 1380))

    def test_overnight_window(self):
        h = (1320, 360)                # 22:00-06:00
        self.assertTrue(art_idle.in_hours(datetime.datetime(2026, 1, 1, 23, 0), h))
        self.assertTrue(art_idle.in_hours(datetime.datetime(2026, 1, 1, 5, 59), h))
        self.assertFalse(art_idle.in_hours(datetime.datetime(2026, 1, 1, 12, 0), h))

    def test_env(self):
        c = art_idle.config_from_env({"ECHO_ART": "off"})
        self.assertFalse(c["enabled"])
        c = art_idle.config_from_env({"ECHO_ART_IDLE_MIN": "0"})
        self.assertFalse(c["enabled"])
        c = art_idle.config_from_env({"ECHO_ART_IDLE_MIN": "3", "ECHO_ART_HOURS": "08:00-20:00"})
        self.assertEqual((c["enabled"], c["idle_min"], c["hours"]), (True, 3.0, (480, 1200)))
        c = art_idle.config_from_env({})
        self.assertEqual((c["enabled"], c["idle_min"], c["hours"]), (True, 10.0, (420, 1380)))
        c = art_idle.config_from_env({"ECHO_ART_IDLE_MIN": "abc"})
        self.assertEqual(c["idle_min"], 10.0)


class Interruptions(unittest.TestCase):
    def test_busy_restarts_the_wait(self):
        r = Rig()
        r.adv(9)
        r.busy_v = "timer ringing"
        self.assertEqual(r.tick(), "busy:timer ringing")
        r.busy_v = None
        r.adv(9)                       # 9 min since the busy tick: still waiting
        self.assertEqual(r.tick(), "wait")
        r.adv(1.5)
        self.assertEqual(r.tick(), "show")

    def test_music_blocks_and_restarts(self):
        r = Rig(music=True)
        r.adv(11)
        self.assertEqual(r.tick(), "music")
        self.assertEqual(r.calls, [])
        r.music_v = False
        r.adv(5)
        self.assertEqual(r.tick(), "wait")

    def test_other_page_blocks(self):
        for pg in ("other",):          # Claude dashboard, cooking page, Spotify in front
            r = Rig(page=pg)
            r.adv(11)
            self.assertEqual(r.tick(), "other")
            self.assertEqual(r.calls, [])
            r.page_v = "home"
            r.adv(9)
            self.assertEqual(r.tick(), "wait")

    def test_unknown_page_retries_without_reset(self):
        r = Rig(page=None)
        r.adv(11)
        self.assertEqual(r.tick(), "unknown")
        r.page_v = "home"
        r.adv(0.5)
        self.assertEqual(r.tick(), "show")

    def test_wake_returns_home_first(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.run(r.art.activity("wake"))
        self.assertEqual(r.calls, ["show", "home"])
        self.assertFalse(r.art.art_on)
        r.adv(9)
        self.assertEqual(r.tick(), "wait")      # the idle wait restarted at the wake

    def test_activity_when_not_showing_only_resets(self):
        r = Rig()
        r.adv(9)
        r.run(r.art.activity("tap"))
        self.assertEqual(r.calls, [])
        r.adv(9)
        self.assertEqual(r.tick(), "wait")

    def test_timer_alert_returns_home(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.busy_v = "timer ringing"
        self.assertEqual(r.tick(), "home:timer ringing")
        self.assertEqual(r.calls, ["show", "home"])

    def test_cooking_start_returns_home(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.busy_v = "cooking"
        self.assertEqual(r.tick(), "home:cooking")
        self.assertFalse(r.art.art_on)

    def test_music_start_returns_home(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.music_v = True
        self.assertEqual(r.tick(), "home:music")
        self.assertEqual(r.calls, ["show", "home"])
        r.music_v = False
        r.adv(1)
        self.assertEqual(r.tick(), "wait")

    def test_tap_on_the_page_restarts_wait(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.page_v = "home"              # the page itself navigated home on the tap
        self.assertEqual(r.tick(), "left")
        self.assertEqual(r.calls, ["show"])    # no second home command
        r.adv(9)
        self.assertEqual(r.tick(), "wait")
        r.adv(1.5)
        self.assertEqual(r.tick(), "show")

    def test_other_app_in_front_during_art(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.page_v = "other"
        self.assertEqual(r.tick(), "left")
        self.assertFalse(r.art.art_on)

    def test_unknown_page_while_art_keeps_art(self):
        r = Rig()
        r.adv(11)
        r.tick()
        r.page_v = None
        self.assertEqual(r.tick(), "art?")
        self.assertTrue(r.art.art_on)

    def test_show_failure_clears_state(self):
        r = Rig()

        async def boom():
            raise RuntimeError("adb gone")
        r.art.show = boom
        r.adv(11)
        self.assertEqual(r.tick(), "show")
        self.assertFalse(r.art.art_on)

    def test_home_failure_is_swallowed(self):
        r = Rig()
        r.adv(11)
        r.tick()

        async def boom():
            raise RuntimeError("adb gone")
        r.art.home = boom
        r.run(r.art.activity("wake"))
        self.assertFalse(r.art.art_on)


class Voice(unittest.TestCase):
    def test_match(self):
        a = Rig().art
        for t in ("Show art.", "show the art", "Show me art", "art mode", "start art mode", "Turn on art mode",
                  "show artwork", "show me paintings", "Hey Jarvis, show art"):
            self.assertEqual(a.match(t), "show", t)
        for t in ("stop art", "Stop art mode.", "turn off art mode", "exit art mode", "close the art", "hide art"):
            self.assertEqual(a.match(t), "stop", t)
        for t in ("what is art", "show me the art of cooking", "play some art rock", "start the timer", "go home",
                  "stop", "article", "show me the weather", "stop the music"):
            self.assertIsNone(a.match(t), t)

    def test_show_art_forces_and_ignores_hours_and_music(self):
        r = Rig(hh=23, mm=30, music=True)
        h, reply = r.run(r.art.command("show art"))
        self.assertEqual((h, reply), (True, ""))
        self.assertEqual(r.calls, ["show"])
        r.adv(5)
        self.assertEqual(r.tick(), "art")      # still there: forced, at 23:35 with music
        r.busy_v = "timer ringing"
        self.assertEqual(r.tick(), "home:timer ringing")   # alerts still win

    def test_stop_art(self):
        r = Rig()
        r.run(r.art.command("show art"))
        h, reply = r.run(r.art.command("stop art"))
        self.assertTrue(h)
        self.assertEqual(r.calls, ["show", "home"])

    def test_stop_art_when_not_showing(self):
        r = Rig()
        h, reply = r.run(r.art.command("stop art"))
        self.assertTrue(h)
        self.assertEqual(r.calls, [])

    def test_show_art_when_off(self):
        r = Rig(enabled=False)
        h, reply = r.run(r.art.command("show art"))
        self.assertEqual((h, reply), (True, "Art mode is off."))
        self.assertEqual(r.calls, [])

    def test_unrelated_not_handled(self):
        r = Rig()
        self.assertEqual(r.run(r.art.command("what time is it")), (False, ""))

    def test_forced_art_survives_a_page_that_is_art(self):
        r = Rig()
        r.run(r.art.command("show art"))
        r.adv(60)
        self.assertEqual(r.tick(), "art")


class Race(unittest.TestCase):
    def test_wake_during_show_goes_home_after(self):
        r = Rig()
        r.adv(11)
        order = []

        async def slow_show():
            order.append("show-start")
            await asyncio.sleep(0.05)
            order.append("show-end")
            r.page_v = "art"

        async def home():
            order.append("home")
            r.page_v = "home"
        r.art.show, r.art.home = slow_show, home

        async def go():
            t = asyncio.ensure_future(r.art.tick())
            await asyncio.sleep(0.01)
            await r.art.activity("wake")
            await t
        asyncio.run(go())
        self.assertEqual(order, ["show-start", "show-end", "home"])
        self.assertFalse(r.art.art_on)


if __name__ == "__main__":
    unittest.main()
