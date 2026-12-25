#!/usr/bin/env python3
"""Tests for echo_reminders.py (S8). Run: python3 test_echo_reminders.py  (fake clock, no audio, no real files)"""
import os
os.environ.update(ECHO_TZ="America/Resolute", ECHO_AGENDA_TZ="America/Resolute")      # the times below are written for this zone
import asyncio
import datetime as dt
import os
import sys
import tempfile
import unittest
import zoneinfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_reminders as er  # noqa: E402

Z = zoneinfo.ZoneInfo("America/Resolute")


def ts(*a):
    return dt.datetime(*a, tzinfo=Z).timestamp()


def local(t):
    return dt.datetime.fromtimestamp(t, Z)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class TestParse(unittest.TestCase):
    NOW = ts(2026, 11, 25, 13, 0)      # Wed 1 pm standard time

    def p(self, text, now=None):
        return er.parse_reminder(text, now or self.NOW)

    def test_at_pm_later_today(self):
        r = self.p("remind me to call the vet at 3 pm")
        self.assertEqual(local(r["due"]).timetuple()[:5], (2026, 11, 25, 15, 0))
        self.assertEqual(r["text"], "call the vet")
        self.assertEqual(r["when"], "today at 3 PM")

    def test_past_time_rolls_to_tomorrow(self):
        r = self.p("remind me at 9 am to stretch")
        self.assertEqual(local(r["due"]).timetuple()[:5], (2026, 11, 26, 9, 0))
        self.assertTrue(r["when"].startswith("tomorrow"))

    def test_bare_hour_picks_next_ahead(self):
        self.assertEqual(local(self.p("remind me at 3 to call mom")["due"]).hour, 15)      # 1 pm now: 3 pm today
        self.assertEqual(local(self.p("remind me at 9 to call mom")["due"]).hour, 21)      # 9 am passed: 9 pm today

    def test_in_minutes(self):
        r = self.p("remind me in 20 minutes to move the laundry")
        self.assertEqual(r["due"], self.NOW + 1200)
        self.assertEqual(r["text"], "move the laundry")
        self.assertEqual(r["when"], "in 20 minutes")
        self.assertEqual(self.p("remind me to check the oven in an hour and a half")["due"], self.NOW + 5400)

    def test_tomorrow_at_9(self):
        r = self.p("remind me tomorrow at 9 to take the trash out")
        self.assertEqual(local(r["due"]).timetuple()[:5], (2026, 11, 26, 9, 0))
        self.assertEqual(r["text"], "take the trash out")

    def test_tomorrow_bare_hours_split_am_pm(self):
        self.assertEqual(local(self.p("remind me tomorrow at 3 to x")["due"]).hour, 15)
        self.assertEqual(local(self.p("remind me tomorrow at 10 to x")["due"]).hour, 10)

    def test_tonight_at_8(self):
        r = self.p("remind me tonight at 8 to call my mom")
        self.assertEqual(local(r["due"]).timetuple()[:5], (2026, 11, 25, 20, 0))
        self.assertEqual(r["text"], "call your mom")

    def test_friday_at_noon(self):
        r = self.p("remind me Friday at noon to pay rent")
        self.assertEqual(local(r["due"]).timetuple()[:5], (2026, 11, 27, 12, 0))
        self.assertEqual(r["when"], "on Friday at noon")

    def test_same_weekday_passed_goes_next_week(self):
        r = self.p("remind me wednesday at 9 am to x")
        self.assertEqual(local(r["due"]).day, 2)       # Dec 2

    def test_word_time_and_minutes(self):
        r = self.p("remind me at nine thirty pm to lock up")
        self.assertEqual(local(r["due"]).timetuple()[3:5], (21, 30))
        self.assertEqual(self.p("remind me at 3:30 pm to x")["when"], "today at 3:30 PM")

    def test_errors(self):
        self.assertIn("When", self.p("remind me to call the vet")["error"])
        self.assertIn("what", self.p("remind me in 5 minutes")["error"])

    def test_dst_fall_back(self):
        # Sat 31 Oct 2026 22:00 daylight time; DST ends Sun 1 Nov 02:00. "tomorrow at 9" is 09:00 standard time = 15:00 UTC (25 h away).
        now = ts(2026, 10, 31, 22, 0)
        r = er.parse_reminder("remind me tomorrow at 9 to wake up", now)
        d = local(r["due"])
        self.assertEqual((d.month, d.day, d.hour, d.minute), (11, 1, 9, 0))
        self.assertEqual(d.utcoffset().total_seconds(), -6 * 3600)
        self.assertEqual(dt.datetime.fromtimestamp(r["due"], dt.timezone.utc).hour, 15)
        self.assertEqual(r["due"] - now, 12 * 3600)       # 11 wall hours, 12 elapsed (a 24 h timer would be wrong)

    def test_dst_spring_forward_and_in_duration_is_elapsed(self):
        # Sat 13 Mar 2027 22:00 standard time; DST starts Sun 14 Mar 02:00 standard time -> 03:00 daylight time. "tomorrow at 9" = 09:00 daylight time = 14:00 UTC.
        now = ts(2027, 3, 13, 22, 0)
        r = er.parse_reminder("remind me tomorrow at 9 to x", now)
        d = local(r["due"])
        self.assertEqual((d.month, d.day, d.hour), (3, 14, 9))
        self.assertEqual(d.utcoffset().total_seconds(), -5 * 3600)
        self.assertEqual(round((r["due"] - now) / 3600), 10)     # 11 wall hours, 10 elapsed
        # a nonexistent wall time (02:30 on the spring-forward day) moves forward, never crashes
        r2 = er.parse_reminder("remind me tomorrow at 2:30 am to x", now)
        self.assertEqual(local(r2["due"]).day, 14)
        # "in 3 hours" is elapsed time across the change
        r3 = er.parse_reminder("remind me in 5 hours to x", now)
        self.assertEqual(r3["due"], now + 5 * 3600)

    def test_in_spans_dst_elapsed_fall(self):
        now = ts(2026, 10, 31, 22, 0)
        r = er.parse_reminder("remind me in 6 hours to x", now)
        self.assertEqual(r["due"] - now, 6 * 3600)


class TestNightHours(unittest.TestCase):
    NOW = ts(2026, 11, 25, 18, 0)      # Wed 6 pm

    def due(self, text, now=None):
        return local(er.parse_reminder(text, now or self.NOW)["due"]).timetuple()[:5]

    def test_after_midnight_belongs_to_the_night_before(self):
        for said, want in (("remind me tonight at 12 to lock up", (2026, 11, 26, 0, 0)),
                           ("remind me tonight at midnight to lock up", (2026, 11, 26, 0, 0)),
                           ("remind me tonight at 1 to lock up", (2026, 11, 26, 1, 0)),
                           ("remind me tonight at 1 am to lock up", (2026, 11, 26, 1, 0)),
                           ("remind me tonight at 8 to lock up", (2026, 11, 25, 20, 0)),
                           ("remind me tomorrow night at 12 to lock up", (2026, 11, 27, 0, 0)),
                           ("remind me tomorrow night at midnight to lock up", (2026, 11, 27, 0, 0)),
                           ("remind me tomorrow night at 1 am to lock up", (2026, 11, 27, 1, 0)),
                           ("remind me friday night at 11 to lock up", (2026, 11, 27, 23, 0)),
                           ("remind me friday night at 12 to lock up", (2026, 11, 28, 0, 0)),
                           ("remind me tomorrow at 12 to eat", (2026, 11, 26, 12, 0))):
            self.assertEqual(self.due(said), want, said)

    def test_said_back(self):
        self.assertEqual(er.parse_reminder("remind me tonight at 12 to lock up", self.NOW)["when"], "tonight at midnight")

    def test_asked_after_midnight(self):
        self.assertEqual(self.due("remind me tonight at 1 to lock up", ts(2026, 11, 26, 0, 30)), (2026, 11, 26, 1, 0))


class TestNotGuessed(unittest.TestCase):
    """A day or a repeat this program cannot keep is refused, not set for another day."""
    NOW = ts(2026, 11, 25, 13, 0)

    def test_dates(self):
        for said in ("remind me on december 28 at 3 pm to call the vet", "remind me to call the vet on december 28th at 3 pm",
                     "remind me at 3 pm on the 28th to call the vet", "remind me december twenty eighth at 3 pm to call the vet",
                     "remind me on the 5th of january at noon to call the vet"):
            self.assertEqual(er.parse_reminder(said, self.NOW), {"error": er.NO_DATES}, said)

    def test_repeats(self):
        for said in ("remind me every day at 8 am to take my pills", "remind me to take my pills every morning at 8",
                     "remind me at 8 pm every monday to take the trash out"):
            self.assertEqual(er.parse_reminder(said, self.NOW), {"error": er.NO_REPEATS}, said)

    def test_a_date_that_is_only_part_of_the_words_is_fine(self):
        for said in ("remind me at 3 pm to plan the december 28 party", "remind me tomorrow at 9 to pay the 5th invoice",
                     "remind me at 3 to check everything", "remind me in 20 minutes to march"):
            self.assertNotIn("error", er.parse_reminder(said, self.NOW), said)


class TestMatch(unittest.TestCase):
    def test_phrases(self):
        for t, i in [("Remind me to call the vet at 3 pm.", "reminder.set"),
                     ("remind me tomorrow at 9 to take the trash out", "reminder.set"),
                     ("set a reminder to call mom at 5", "reminder.set"),
                     ("what are my reminders", "reminder.list"), ("what reminders do I have", "reminder.list"),
                     ("list my reminders", "reminder.list"),
                     ("cancel the vet reminder", "reminder.cancel"), ("cancel all reminders", "reminder.cancel_all"),
                     ("cancel the reminder", "reminder.cancel")]:
            self.assertEqual(er.match(t)[0], i, t)
        self.assertEqual(er.match("cancel the vet reminder")[1]["name"], "vet")
        for t in ["set a timer for 10 minutes", "cancel the timer", "play some jazz", "stop", "what time is it", "add milk to the shopping list"]:
            self.assertIsNone(er.match(t)[0], t)


class Rig:
    def __init__(self, path, now):
        self.clock = Clock(now)
        self.said, self.ev = [], []

        async def speak(t):
            self.said.append((self.clock.t, t))
        self.m = er.ReminderManager(path, clock=self.clock, speak=speak, busy=lambda: False,
                                    duck_start=lambda: self.ev.append("duck_start"), duck_end=lambda: self.ev.append("duck_end"))

    def tick(self, adv=0):
        self.clock.t += adv
        asyncio.run(self.m.tick())


class TestManager(unittest.TestCase):
    NOW = ts(2026, 11, 25, 13, 0)

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "sub", "reminders.json")

    def test_the_right_one(self):
        r = Rig(self.path, self.NOW)
        r.m.add_reminder(self.NOW + 3600, "defrost the steak")
        self.assertEqual(r.m.handle("reminder.cancel", {"name": "tea"}), "I have no tea reminder.")
        self.assertEqual(r.m.handle("reminder.cancel", {"name": "steak"}), "Canceled the reminder to defrost the steak.")

    def test_cancel_without_a_name_means_the_one_that_rings(self):
        r = Rig(self.path, self.NOW)
        r.m.add_reminder(self.NOW + 5, "call the vet")
        r.m.add_reminder(self.NOW + 3600, "take the trash out")
        r.clock.t += 6
        asyncio.run(r.m.tick())
        self.assertEqual(r.m.handle("reminder.cancel", {}), "Reminder stopped.")
        self.assertEqual([t["name"] for t in r.m.timers], ["take the trash out"])

    def test_set_list_cancel(self):
        r = Rig(self.path, self.NOW)
        self.assertEqual(r.m.handle("reminder.set", {"text": "remind me to call the vet at 3 pm"}),
                         "Okay. I will remind you to call the vet today at 3 PM.")
        r.m.handle("reminder.set", {"text": "remind me tomorrow at 9 to take the trash out"})
        out = r.m.handle("reminder.list", {})
        self.assertIn("You have 2 reminders.", out)
        self.assertIn("Call the vet, today at 3 PM.", out)
        self.assertIn("Take the trash out, tomorrow at 9 AM.", out)
        self.assertEqual(r.m.handle("reminder.cancel", {"name": "vet"}), "Canceled the reminder to call the vet.")
        self.assertEqual(len(r.m.pending()), 1)
        self.assertEqual(r.m.handle("reminder.cancel", {"name": "dentist"}), "I have no dentist reminder.")
        self.assertEqual(r.m.handle("reminder.cancel_all", {}), "All reminders canceled.")
        self.assertEqual(r.m.handle("reminder.list", {}), "You have no reminders.")

    def test_list_caps_at_six(self):
        r = Rig(self.path, self.NOW)
        for i in range(8):
            r.m.add_reminder(self.NOW + 3600 * (i + 1), f"thing {i}")
        out = r.m.handle("reminder.list", {})
        self.assertIn("You have 8 reminders.", out)
        self.assertIn("Thing 5,", out)
        self.assertNotIn("Thing 6", out)
        self.assertTrue(out.endswith("And 2 more."))

    def test_alert_repeats_until_ack(self):
        r = Rig(self.path, self.NOW)
        r.m.handle("reminder.set", {"text": "remind me in 10 minutes to stir"})
        r.tick(599)
        self.assertEqual(r.said, [])
        r.tick(2)
        self.assertEqual([t for _, t in r.said], ["Reminder: stir."])
        self.assertTrue(r.m.ctx()["timer_alert"])
        r.tick(21)
        self.assertEqual(len(r.said), 2)
        self.assertEqual(r.ev, ["duck_start"])
        r.m.ack()
        self.assertEqual(r.ev, ["duck_start", "duck_end"])
        r.tick(60)
        self.assertEqual(len(r.said), 2)

    def test_alert_gives_up_after_5_minutes(self):
        r = Rig(self.path, self.NOW)
        r.m.add_reminder(self.NOW + 5, "x")
        r.tick(6)
        for _ in range(16):
            r.tick(20)
        self.assertEqual(r.m.ringing(), [])
        self.assertLessEqual(len(r.said), 16)
        self.assertEqual(r.ev[-1], "duck_end")

    def test_survives_restart_and_late_announce(self):
        r = Rig(self.path, self.NOW)
        r.m.add_reminder(self.NOW + 600, "call the vet")
        r.m.add_reminder(self.NOW + 7200, "later")
        r2 = Rig(self.path, self.NOW + 300)
        self.assertEqual(len(r2.m.pending()), 2)
        r3 = Rig(self.path, self.NOW + 600 + 180)           # listener was down when it came due
        r3.tick(0)
        self.assertEqual(r3.said[0][1], "Reminder, from 3 minutes ago: call the vet.")
        self.assertEqual(len(r3.m.pending()), 1)

    def test_error_replies_do_not_store(self):
        r = Rig(self.path, self.NOW)
        self.assertIn("When", r.m.handle("reminder.set", {"text": "remind me to dance"}))
        self.assertEqual(r.m.timers, [])
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
