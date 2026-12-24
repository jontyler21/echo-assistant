#!/usr/bin/env python3
"""Tests for echo_timers.py and the timer phrases in voice_commands.py. Run: python3 test_echo_timers.py"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_timers as et  # noqa: E402
import voice_commands as vc  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def run(c):
    return asyncio.run(c)


class Rig:
    def __init__(self, path, clock=None, busy=False):
        self.clock = clock or Clock()
        self.said, self.ev = [], []
        self.is_busy = busy

        async def speak(text):
            self.said.append((self.clock.t, text))

        self.tm = et.TimerManager(path, clock=self.clock, speak=speak, busy=lambda: self.is_busy,
                                  pause_music=lambda: self.ev.append("pause"),
                                  duck_start=lambda: self.ev.append("duck_start"),
                                  duck_end=lambda: self.ev.append("duck_end"))

    def tick(self, advance=0):
        self.clock.t += advance
        run(self.tm.tick())


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "sub", "timers.json")

    def rig(self, **kw):
        return Rig(self.path, **kw)


class TestParsing(unittest.TestCase):
    def test_durations(self):
        cases = {"ten minutes": 600, "an hour and a half": 5400, "90 seconds": 90, "1 hour 15 minutes": 4500,
                 "two and a half minutes": 150, "half an hour": 1800, "ten minute": 600, "twenty five minutes": 1500,
                 "one hour and fifteen minutes": 4500, "1:30": 90, "45": 2700, "a minute": 60,
                 "an hour": 3600, "15 minutes from now": 900, "a quarter of an hour": 900,
                 "two hours": 7200, "thirty seconds": 30}
        for s, want in cases.items():
            self.assertEqual(vc.parse_timer_duration(s), want, s)
        for s in ("banana", "", "0 minutes", "30 hours", "the pizza"):
            self.assertIsNone(vc.parse_timer_duration(s), s)

    def test_phrases(self):
        M = vc.match
        self.assertEqual(M("set a timer for 10 minutes"), ("timer.set", {"seconds": 600}))
        self.assertEqual(M("set a pasta timer for 9 minutes"), ("timer.set", {"name": "pasta", "seconds": 540}))
        self.assertEqual(M("set a ten minute timer"), ("timer.set", {"seconds": 600}))
        self.assertEqual(M("a 5 minute egg timer"), ("timer.set", {"name": "egg", "seconds": 300}))
        self.assertEqual(M("set a timer for an hour and a half"), ("timer.set", {"seconds": 5400}))
        self.assertEqual(M("set a timer for 1 hour 15 minutes"), ("timer.set", {"seconds": 4500}))
        self.assertEqual(M("set a timer for 90 seconds"), ("timer.set", {"seconds": 90}))
        self.assertEqual(M("how much time is left"), ("timer.left", {}))
        self.assertEqual(M("how much time is left on the pasta timer"), ("timer.left", {"name": "pasta"}))
        self.assertEqual(M("what timers are running"), ("timer.left", {}))
        self.assertEqual(M("cancel the pasta timer"), ("timer.cancel", {"name": "pasta"}))
        self.assertEqual(M("cancel the timer"), ("timer.cancel", {}))
        self.assertEqual(M("cancel all timers"), ("timer.cancel_all", {}))
        self.assertEqual(M("add 2 minutes to the pasta timer"), ("timer.add", {"name": "pasta", "seconds": 120}))
        self.assertEqual(M("add two minutes to the timer"), ("timer.add", {"seconds": 120}))

    def test_sleep_timer_not_taken(self):
        M = vc.match
        self.assertEqual(M("set a sleep timer for 20 minutes"), ("spotify.sleep_timer", {"seconds": 1200}))
        self.assertEqual(M("stop the music in 20 minutes")[0], "spotify.sleep_timer")
        self.assertEqual(M("cancel the sleep timer")[0], "spotify.sleep_cancel")

    def test_ctx_words(self):
        M = vc.match
        for w in ("stop", "cancel", "okay", "yes", "no", "never mind", "be quiet"):
            self.assertEqual(M(w, {"timer_alert": True})[0], "timer.ack", w)
        self.assertEqual(M("stop")[0], None)
        self.assertEqual(M("cancel", {"sleep_timer": True})[0], "spotify.sleep_cancel")
        self.assertEqual(M("cancel")[0], None)
        self.assertEqual(M("yes", {"pending_confirm": True})[0], "confirm.yes")
        self.assertEqual(M("no", {"pending_confirm": True})[0], "confirm.no")
        self.assertEqual(M("stop", {"pending_confirm": True})[0], "confirm.no")
        self.assertEqual(M("stop", {"music_playing": True})[0], "spotify.pause")


class TestTimers(Base):
    def test_set_several_named_and_left(self):
        r = self.rig()
        self.assertEqual(r.tm.handle("timer.set", {"seconds": 600}), "Timer 1 set for 10 minutes.")
        self.assertEqual(r.tm.handle("timer.set", {"seconds": 540, "name": "pasta"}), "Pasta timer set for 9 minutes.")
        self.assertEqual(r.tm.handle("timer.set", {"seconds": 90, "name": "pasta"}), "Pasta 2 timer set for 1 minute 30 seconds.")
        r.clock.t += 30
        self.assertEqual(r.tm.handle("timer.left", {"name": "pasta"}), "Pasta timer: 8 minutes 30 seconds left.")
        self.assertIn("Pasta 2, 1 minute.", r.tm.handle("timer.left", {}))
        self.assertEqual(len(r.tm.list_running()), 3)

    def test_no_duration_asks(self):
        r = self.rig()
        self.assertTrue(r.tm.handle("timer.set", {"name": "rice"}).startswith("For how long?"))
        self.assertEqual(r.tm.timers, [])

    def test_cancel_needs_name_when_several(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 60, "name": "rice"})
        r.tm.handle("timer.set", {"seconds": 60, "name": "pasta"})
        self.assertTrue(r.tm.handle("timer.cancel", {}).startswith("Which timer?"))
        self.assertEqual(r.tm.handle("timer.cancel", {"name": "pasta"}), "Pasta timer canceled.")
        self.assertEqual(r.tm.handle("timer.cancel", {}), "Rice timer canceled.")
        self.assertEqual(r.tm.handle("timer.cancel", {}), "No timers running.")
        self.assertEqual(r.tm.handle("timer.left", {}), "No timers running.")

    def test_cancel_all_and_fuzzy_name(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 60, "name": "pasta"})
        r.tm.handle("timer.set", {"seconds": 60, "name": "rice"})
        self.assertEqual(r.tm.find("pasta timer")["name"], "Pasta")
        self.assertEqual(r.tm.find("pastor")["name"], "Pasta")
        self.assertEqual(r.tm.handle("timer.cancel_all", {}), "All timers canceled.")
        self.assertEqual(r.tm.handle("timer.cancel_all", {}), "No timers running.")

    def test_add(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 600, "name": "pasta"})
        r.clock.t += 100
        self.assertEqual(r.tm.handle("timer.add", {"seconds": 120, "name": "pasta"}), "Pasta timer: 10 minutes left.")
        self.assertEqual(r.tm.handle("timer.add", {"seconds": 60}), "Pasta timer: 11 minutes left.")
        self.assertEqual(r.tm.handle("timer.add", {"seconds": 60, "name": "soup"}), "I have no soup timer.")

    def test_limits(self):
        r = self.rig()
        for i in range(et.MAX_TIMERS):
            r.tm.handle("timer.set", {"seconds": 60})
        self.assertIn("too many", r.tm.handle("timer.set", {"seconds": 60}))

    def test_fmt(self):
        self.assertEqual(et.fmt_dur(90), "1 minute 30 seconds")
        self.assertEqual(et.fmt_dur(3600), "1 hour")
        self.assertEqual(et.fmt_dur(4500), "1 hour 15 minutes")
        self.assertEqual(et.fmt_dur(1), "1 second")


class TestAlert(Base):
    def test_alert_repeat_ack_and_duck(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 60, "name": "pasta"})
        r.tick(59)
        self.assertEqual(r.said, [])
        r.tick(2)
        self.assertEqual([t for _, t in r.said], ["Pasta timer is done."])
        self.assertEqual(r.ev, ["duck_start"])
        r.tick(10)
        self.assertEqual(len(r.said), 1)
        r.tick(10)           # 20 s after the first
        self.assertEqual(len(r.said), 2)
        self.assertTrue(r.tm.ctx()["timer_alert"])
        self.assertEqual(vc.match("stop", r.tm.ctx())[0], "timer.ack")
        self.assertEqual(r.tm.handle("timer.ack", {}), "")
        self.assertEqual(r.ev, ["duck_start"])          # music stays paused until the command session ends
        r.tm.release()
        self.assertEqual(r.ev, ["duck_start", "duck_end"])
        r.tm.release()
        self.assertEqual(r.ev, ["duck_start", "duck_end"])
        self.assertEqual(r.tm.timers, [])
        self.assertTrue(r.tm.ctx()["timer_alert"])      # grace: a late "stop" still routes to ack
        r.tick(60)
        self.assertEqual(len(r.said), 2)
        self.assertFalse(r.tm.ctx()["timer_alert"])
        r.tick(et.ACK_GRACE + 1)
        self.assertFalse(r.tm.ctx()["timer_alert"])

    def test_max_five_minutes(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 10})
        r.tick(11)
        for _ in range(40):
            r.tick(10)
        self.assertEqual(len(r.said), 15)       # at 0, 20, ... 280 s (not at 300)
        self.assertEqual(r.tm.timers, [])
        self.assertEqual(r.ev, ["duck_start", "duck_end"])

    def test_two_timers_one_alert_then_one_left(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 60, "name": "pasta"})
        r.tm.handle("timer.set", {"seconds": 60, "name": "rice"})
        r.tm.handle("timer.set", {"seconds": 600, "name": "roast"})
        r.tick(61)
        self.assertEqual(r.said[-1][1], "Pasta and Rice timers are done.")
        r.tm.ack()
        self.assertEqual([t["name"] for t in r.tm.timers], ["Roast"])
        r.tick(5)
        self.assertEqual(len(r.said), 1)

    def test_busy_defers_alert(self):
        r = self.rig(busy=True)
        r.tm.handle("timer.set", {"seconds": 10})
        r.tick(15)
        r.tick(30)
        self.assertEqual(r.said, [])
        r.is_busy = False
        r.tick(1)
        self.assertEqual(len(r.said), 1)
        self.assertEqual(r.said[0][1], "Timer 1 is done.")

    def test_cancel_ringing_ends_duck(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 10, "name": "egg"})
        r.tick(11)
        self.assertEqual(r.tm.handle("timer.cancel", {"name": "egg"}), "Egg timer canceled.")
        self.assertEqual(r.ev, ["duck_start", "duck_end"])

    def test_add_to_ringing_restarts(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 10, "name": "egg"})
        r.tick(11)
        r.tm.handle("timer.add", {"seconds": 120, "name": "egg"})
        self.assertEqual(r.tm.ringing(), [])
        self.assertEqual(r.ev, ["duck_start", "duck_end"])
        self.assertEqual(r.tm.list_running()[0]["name"], "Egg")


class TestPersistence(Base):
    def test_survives_restart_with_absolute_end(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 600, "name": "pasta"})
        with open(self.path) as f:
            d = json.load(f)
        self.assertEqual(d["timers"][0]["end"], 1_000_600.0)
        self.assertFalse([f for f in os.listdir(os.path.dirname(self.path)) if ".tmp" in f])
        r2 = self.rig(clock=Clock(1_000_100.0))
        self.assertEqual(r2.tm.left_text("pasta"), "Pasta timer: 8 minutes 20 seconds left.")
        r2.tm.handle("timer.set", {"seconds": 5, "name": "pasta"})
        self.assertEqual(r2.tm.timers[-1]["id"], 2)

    def test_missed_alert_announced_late(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 60, "name": "rice"})
        r2 = self.rig(clock=Clock(1_000_000.0 + 60 + 125))
        r2.tick()
        self.assertEqual(r2.said[0][1], "The Rice timer finished 2 minutes 5 seconds ago.")
        r2.tick(20)
        self.assertEqual(r2.said[1][1], "Rice timer is done.")

    def test_ringing_survives_restart_and_corrupt_file(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 10, "name": "egg"})
        r.tick(11)
        r2 = self.rig(clock=Clock(r.clock.t + 3))
        r2.tick()
        self.assertEqual(len(r2.said), 1)
        with open(self.path, "w") as f:
            f.write("{not json")
        r3 = self.rig()
        self.assertEqual(r3.tm.timers, [])
        self.assertTrue(os.path.exists(self.path + ".corrupt"))

    def test_ack_removed_from_disk(self):
        r = self.rig()
        r.tm.handle("timer.set", {"seconds": 10})
        r.tick(11)
        r.tm.ack()
        with open(self.path) as f:
            self.assertEqual(json.load(f)["timers"], [])


class TestSleep(Base):
    def test_sleep_timer_pauses_music(self):
        r = self.rig()
        self.assertEqual(r.tm.handle("spotify.sleep_timer", {"seconds": 1200}), "Music will stop in 20 minutes.")
        self.assertTrue(r.tm.ctx()["sleep_timer"])
        self.assertEqual(vc.match("cancel", r.tm.ctx())[0], "spotify.sleep_cancel")
        r.tick(1199)
        self.assertEqual(r.ev, [])
        r.tick(2)
        self.assertEqual(r.ev, ["pause"])
        self.assertFalse(r.tm.ctx()["sleep_timer"])
        r.tick(5000)
        self.assertEqual(r.ev, ["pause"])

    def test_sleep_cancel_and_restart(self):
        r = self.rig()
        r.tm.handle("spotify.sleep_timer", {"seconds": 600})
        r2 = self.rig(clock=Clock(1_000_100.0))
        self.assertTrue(r2.tm.ctx()["sleep_timer"])
        self.assertEqual(r2.tm.handle("spotify.sleep_cancel", {}), "Sleep timer canceled.")
        self.assertEqual(r2.tm.handle("spotify.sleep_cancel", {}), "No sleep timer is set.")
        self.assertIn("twenty minutes", r2.tm.handle("spotify.sleep_timer", {"seconds": "end_of_track"}))
        r2.tick(9999)
        self.assertEqual(r2.ev, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
