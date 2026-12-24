"""Offline tests for the agenda (echo_calendar.py), its voice phrases (voice_commands.py), its wiring in
echo_listener.py and the agenda page (echo-ops/agenda-20261125/agenda.html).

  python3 -I test_agenda.py

No network, no Home Assistant, no Echo: HA's REST API is a stub. The event fixtures are in the exact shape HA
2026.11.2's GET /api/calendars/<entity> returned for testdata/agenda_synthetic.ics on 2026-11-25 (weekly
standup with EXDATE and a moved instance across the November DST change, all-day and multi-day events,
an event crossing midnight, an America/New_York event, the March 2027 spring-forward week). HA's own parsing
of that .ics is checked separately (needs the container):
  docker exec -i -e AGENDA_ICS="$(cat testdata/agenda_synthetic.ics)" homeassistant python3 - \
      < ../echo-ops/agenda-20261125/verify_ha_ical.py
"""
import os
os.environ.update(ECHO_TZ="America/Resolute", ECHO_AGENDA_TZ="America/Resolute")      # the times below are written for this zone
import asyncio
import base64
import datetime as dt
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_calendar as C    # noqa: E402
import voice_commands as V   # noqa: E402

TZ = C.TZ
PAGE = os.path.join(os.path.dirname(HERE), "web", "agenda.html")


def at(y, m, d, h=0, mi=0):
    return dt.datetime(y, m, d, h, mi, tzinfo=TZ)


def ev(summary, start, end):
    """HA's JSON: all-day {'date'}, timed {'dateTime'} with the local offset."""
    def side(x):
        return {"date": x} if len(x) == 10 else {"dateTime": x}
    return {"start": side(start), "end": side(end), "summary": summary, "description": None, "location": None,
            "uid": summary + "@test", "recurrence_id": None, "rrule": None, "status": "confirmed"}


# what HA served for agenda_synthetic.ics (as local time), plus a holiday
SYNTH = [
    ev("Weekly standup", "2026-10-26T09:00:00-05:00", "2026-10-26T09:30:00-05:00"),
    ev("Weekly standup", "2026-11-02T09:00:00-06:00", "2026-11-02T09:30:00-06:00"),   # after DST ended: still 9
    ev("Evening walk", "2026-11-02T21:30:00-06:00", "2026-11-02T21:45:00-06:00"),
    ev("Weekly standup (moved)", "2026-11-16T14:00:00-06:00", "2026-11-16T14:30:00-06:00"),
    ev("Weekly standup", "2026-11-23T09:00:00-06:00", "2026-11-23T09:30:00-06:00"),
    ev("Thanksgiving day", "2026-11-26T14:30:00-06:00", "2026-11-26T15:30:00-06:00"),
    ev("Trash day", "2026-11-27", "2026-11-28"),
    ev("Grandma visiting", "2026-11-27", "2026-11-30"),
    ev("Call with Aunt Jo", "2026-11-27T10:00:00-05:00", "2026-11-27T10:30:00-05:00"),   # New York time
    ev("Late movie", "2026-11-27T23:00:00-06:00", "2026-11-28T01:00:00-06:00"),
    ev("Weekly standup", "2026-11-30T09:00:00-06:00", "2026-11-30T09:30:00-06:00"),
    ev("Sunday brunch", "2027-03-07T10:00:00-06:00", "2027-03-07T11:00:00-06:00"),
    ev("Sunday brunch", "2027-03-14T10:00:00-05:00", "2027-03-14T11:00:00-05:00"),   # spring-forward day
]
EVENTS = C.parse_ha_events(SYNTH)


class FakeHA:
    """Stub of HA's REST API as echo_calendar.Agenda calls it."""

    def __init__(self, items=SYNTH, state="off"):
        self.items, self.state, self.calls, self.down, self.missing = items, state, [], False, False

    def __call__(self, method, path, body=None, timeout=20):
        self.calls.append((method, path.split("?")[0]))
        if self.down:
            raise urllib.error.URLError("connection refused")
        if self.missing and path.startswith("/api/states/"):
            raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
        if path.startswith("/api/services/homeassistant/update_entity"):
            assert body == {"entity_id": C.ENTITY}
            return []
        if path.startswith("/api/states/"):
            return {"entity_id": C.ENTITY, "state": self.state}
        if path.startswith("/api/calendars/"):
            return self.items
        raise AssertionError(path)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class TestWords(unittest.TestCase):
    def test_times(self):
        self.assertEqual(C.say_time(at(2026, 11, 26, 9)), "9 am")
        self.assertEqual(C.say_time(at(2026, 11, 26, 14, 30)), "2:30 pm")
        self.assertEqual(C.say_time(at(2026, 11, 26, 12)), "noon")
        self.assertEqual(C.say_time(at(2026, 11, 26, 0)), "midnight")
        self.assertEqual(C.say_time(at(2026, 11, 26, 0, 5)), "12:05 am")

    def test_days(self):
        t = dt.date(2026, 11, 25)
        self.assertEqual(C.say_day(t, t), "today")
        self.assertEqual(C.say_day(dt.date(2026, 11, 26), t), "tomorrow")
        self.assertEqual(C.say_day(dt.date(2026, 11, 27), t), "Friday")
        self.assertEqual(C.say_day(dt.date(2026, 12, 7), t), "Monday, December 7")


class TestReplies(unittest.TestCase):
    def test_tomorrow_real_feed_event(self):
        now = at(2026, 11, 25, 13, 50)
        self.assertEqual(C.day_reply(EVENTS, dt.date(2026, 11, 26), now),
                         "Tomorrow you have one thing: Thanksgiving day at 2:30 pm.")

    def test_nothing_today(self):
        self.assertEqual(C.day_reply(EVENTS, dt.date(2026, 11, 25), at(2026, 11, 25, 8)), "Nothing on the calendar today.")

    def test_nothing_else_today(self):
        now = at(2026, 11, 26, 16)
        self.assertEqual(C.day_reply(EVENTS, now.date(), now), "Nothing else on the calendar today.")

    def test_all_day_multi_day_and_new_york_time(self):
        now = at(2026, 11, 27, 7)
        self.assertEqual(C.day_reply(EVENTS, now.date(), now),
                         "Today you have four things: Grandma visiting, all day, Trash day, all day, "
                         "Call with Aunt Jo at 9 am, and Late movie at 11 pm.")

    def test_crossing_midnight_and_exclusive_all_day_end(self):
        now = at(2026, 11, 27, 20)
        self.assertEqual(C.day_reply(EVENTS, dt.date(2026, 11, 28), now),
                         "Tomorrow you have two things: Grandma visiting, all day, and Late movie until 1 am.")
        self.assertEqual(C.day_reply(EVENTS, dt.date(2026, 11, 30), at(2026, 11, 29, 9)),
                         "Tomorrow you have one thing: Weekly standup at 9 am.")   # Grandma ended the day before

    def test_dst_weeks(self):
        self.assertIn("Weekly standup at 9 am", C.day_reply(EVENTS, dt.date(2026, 11, 2), at(2026, 11, 1, 12)))
        self.assertIn("Weekly standup at 9 am", C.day_reply(EVENTS, dt.date(2026, 10, 26), at(2026, 10, 25, 12)))
        self.assertIn("Sunday brunch at 10 am", C.day_reply(EVENTS, dt.date(2027, 3, 14), at(2027, 3, 13, 12)))
        self.assertIn("Sunday brunch at 10 am", C.day_reply(EVENTS, dt.date(2027, 3, 7), at(2027, 3, 6, 12)))

    def test_at_most_five_then_more(self):
        many = C.parse_ha_events([ev(f"Thing {i}", f"2026-12-01T{8 + i:02d}:00:00-06:00", f"2026-12-01T{8 + i:02d}:30:00-06:00")
                                  for i in range(7)])
        r = C.day_reply(many, dt.date(2026, 12, 1), at(2026, 12, 1, 6))
        self.assertTrue(r.startswith("Today you have seven things: Thing 0 at 8 am, "), r)
        self.assertTrue(r.endswith("Thing 4 at noon, and 2 more."), r)

    def test_weekday(self):
        r = C.day_reply(EVENTS, dt.date(2026, 11, 27), at(2026, 11, 25, 9))
        self.assertTrue(r.startswith("On Friday you have four things"), r)
        self.assertEqual(C.day_reply(EVENTS, dt.date(2026, 12, 1), at(2026, 11, 25, 9)), "Nothing on the calendar on Tuesday.")

    def test_week(self):
        r = C.week_reply(EVENTS, at(2026, 11, 25, 9))
        self.assertEqual(r, "This week you have six things. Tomorrow, Thanksgiving day at 2:30 pm; Friday, Grandma visiting, all day, "
                            "Trash day, all day, Call with Aunt Jo at 9 am, and Late movie at 11 pm; and 1 more.")
        self.assertEqual(C.week_reply(EVENTS, at(2026, 12, 2, 9)), "Nothing on the calendar this week.")

    def test_next(self):
        self.assertEqual(C.next_reply(EVENTS, at(2026, 11, 25, 13)), "Next up: Thanksgiving day, tomorrow at 2:30 pm.")
        self.assertEqual(C.next_reply(EVENTS, at(2026, 11, 26, 15)),
                         "Right now: Thanksgiving day, until 3:30 pm. Next up: Grandma visiting, tomorrow, all day.")
        self.assertEqual(C.next_reply(EVENTS, at(2027, 4, 1, 9)), "Nothing coming up on the calendar.")

    def test_when(self):
        now = at(2026, 11, 25, 13)
        self.assertEqual(C.when_reply(EVENTS, "thanksgiving", now), "Thanksgiving day is tomorrow at 2:30 pm.")
        self.assertEqual(C.when_reply(EVENTS, "thanks giving", now), "Thanksgiving day is tomorrow at 2:30 pm.")
        self.assertEqual(C.when_reply(EVENTS, "grandma visiting", now), "Grandma visiting is Friday, all day.")
        self.assertEqual(C.when_reply(EVENTS, "the late movie", now), "Late movie is Friday at 11 pm.")
        self.assertIsNone(C.when_reply(EVENTS, "sunset", now))
        self.assertIsNone(C.when_reply(EVENTS, "timer done", now))
        self.assertEqual(C.when_reply(EVENTS, "thanksgiving", at(2026, 11, 26, 15)),
                         "Thanksgiving day is on now, until 3:30 pm.")

    def test_page_payload(self):
        p = C.page_payload(EVENTS, at(2026, 11, 26, 15), None)
        self.assertEqual(len(p["days"]), 7)
        self.assertEqual(p["days"][0], {"l": "Today", "i": [{"t": "2:30 pm", "s": "Thanksgiving day"}], "m": 0})
        self.assertEqual(p["days"][1]["l"], "Tomorrow")
        self.assertEqual(p["days"][2]["i"], [{"t": "All day", "s": "Grandma visiting"}, {"t": "until 1 am", "s": "Late movie"}])
        self.assertEqual(p["days"][3]["l"], "Sunday 29")


class TestAgendaCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "sub", "cache.json")
        self.ha = FakeHA()
        self.clock = Clock(at(2026, 11, 25, 13))
        self.logs = []
        self.a = self.mk()

    def mk(self):
        return C.Agenda("http://ha", lambda: "tok", log=self.logs.append, now_fn=self.clock, http=self.ha, cache_file=self.cache)

    def test_answer_and_rate_limit(self):
        self.assertEqual(self.a.answer("agenda.day", {"day": "tomorrow"}),
                         "Tomorrow you have one thing: Thanksgiving day at 2:30 pm.")
        self.assertEqual([c[1] for c in self.ha.calls],
                         ["/api/services/homeassistant/update_entity", "/api/states/" + C.ENTITY, "/api/calendars/" + C.ENTITY])
        self.a.answer("agenda.next", {})
        self.assertEqual(len(self.ha.calls), 3)          # within 5 minutes: the cached copy, no new fetch
        self.a.last_try -= C.REFRESH_S + 1
        self.a.answer("agenda.next", {})
        self.assertEqual(len(self.ha.calls), 6)

    def test_cache_file_private_and_reloaded(self):
        self.a.answer("agenda.day", {})
        self.assertEqual(stat.S_IMODE(os.stat(self.cache).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.cache)).st_mode), 0o700)
        with open(self.cache) as f:
            self.assertNotIn("private" + "-", f.read())   # never the secret address (this module never has it)
        self.ha.down = True
        b = self.mk()                                  # a listener restart while HA is down
        self.clock.t = at(2026, 11, 25, 15)
        self.assertEqual(b.answer("agenda.day", {"day": "tomorrow"}),
                         "As of 1 pm, tomorrow you have one thing: Thanksgiving day at 2:30 pm.")

    def test_google_unreachable_says_as_of(self):
        self.a.answer("agenda.day", {})
        self.ha.state = "unavailable"
        self.ha.items = []                             # would be wrong to take: HA's copy is not newer than ours here
        self.clock.t = at(2026, 11, 25, 13, 40)
        self.a.last_try -= C.REFRESH_S + 1
        self.assertEqual(self.a.answer("agenda.next", {}),
                         "As of 1 pm, next up: Thanksgiving day, tomorrow at 2:30 pm.")
        self.assertTrue(any("not reachable" in m for m in self.logs))

    def test_fresh_has_no_prefix(self):
        self.clock.t = at(2026, 11, 25, 13, 10)
        self.assertTrue(self.a.answer("agenda.next", {}).startswith("Next up:"))

    def test_first_start_with_google_down_uses_has_copy(self):
        self.ha.state = "unavailable"
        r = self.a.answer("agenda.next", {})
        self.assertEqual(r, "This may be out of date. Next up: Thanksgiving day, tomorrow at 2:30 pm.")

    def test_nothing_cached_and_ha_down(self):
        self.ha.down = True
        self.assertEqual(self.a.answer("agenda.day", {}), "I can not reach the calendar right now.")
        self.assertIsNone(self.a.payload())

    def test_not_set_up(self):
        self.ha.missing = True
        self.assertEqual(self.a.answer("agenda.day", {}), "The family calendar is not set up in Home Assistant yet.")

    def test_when_without_match_is_none(self):
        self.assertIsNone(self.a.answer("agenda.when", {"title": "sunset"}))

    def test_logs_hold_no_event_text(self):
        self.a.answer("agenda.day", {"day": "tomorrow"})
        self.assertFalse(any("Thanksgiving" in m for m in self.logs), self.logs)


class TestPhrases(unittest.TestCase):
    CASES = [
        ("What's my day look like?", "agenda.day", {"day": "today"}),
        ("what does my day look like", "agenda.day", {"day": "today"}),
        ("what's on today", "agenda.day", {"day": "today"}),
        ("What's on tomorrow?", "agenda.day", {"day": "tomorrow"}),
        ("what's on the calendar tomorrow", "agenda.day", {"day": "tomorrow"}),
        ("what do I have tomorrow", "agenda.day", {"day": "tomorrow"}),
        ("what's on Thursday", "agenda.day", {"day": "thursday"}),
        ("tomorrow's schedule", "agenda.day", {"day": "tomorrow"}),
        ("hey jarvis what's my schedule today", "agenda.day", {"day": "today"}),
        ("what's on this week", "agenda.week", {}),
        ("what does my week look like", "agenda.week", {}),
        ("what's on my agenda for this week", "agenda.week", {}),
        ("what's next on the calendar", "agenda.next", {}),
        ("what's my next event", "agenda.next", {}),
        ("when is my next appointment", "agenda.next", {}),
        ("When is Thanksgiving?", "agenda.when", {"title": "thanksgiving"}),
        ("when's the dentist", "agenda.when", {"title": "dentist"}),
        ("show my calendar", "agenda.show", {}),
        ("show me the family calendar", "agenda.show", {}),
        # not ours
        ("what time is it", None, {}),
        ("when is sunset", None, {}),
        ("what is next", None, {}),
        ("next song", "spotify.next", {}),
        ("what is the dog doing", "dog.activity", {}),
        ("how much time is left on the timer", "timer.left", {}),
    ]

    def test_phrases(self):
        for text, want, args in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(V.match(text), (want, args))


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestListenerWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import echo_listener
        cls.L = echo_listener

    def setUp(self):
        L = self.L
        self.saved = (L.log, L.spotify_echo.pending, L.ensure_wallpanel_front, L.navigate_verified)
        L.log = lambda m: None
        L.spotify_echo.pending = lambda: False
        self.navs = []
        L.ensure_wallpanel_front = lambda: "front"
        L.navigate_verified = lambda url: (self.navs.append(url), (True, 1))[1]
        lis = L.Listener.__new__(L.Listener)          # no __init__: no threads, no Echo
        lis.lat, lis.args = {}, type("A", (), {"show": False, "inject": True})()
        lis.in_capture, lis.tap_at, lis.mute_until = False, None, 0.0
        lis.vs = type("VS", (), {"state": "idle", "set": lambda self, *a, **k: None})()
        for k in ("timers", "cooking", "reminders", "lists"):
            setattr(lis, k, None)
        self.ha = FakeHA()
        lis.agenda = C.Agenda("http://ha", lambda: "tok", log=lambda m: None, now_fn=Clock(at(2026, 11, 25, 13)),
                              http=self.ha, cache_file=os.path.join(tempfile.mkdtemp(), "c.json"))
        self.said, self.ha_asked = [], []

        async def say(t, cache=True):
            self.said.append((t, cache))

        async def ask_ha(text):
            self.ha_asked.append(text)
        lis.say, lis.ask_home_assistant = say, ask_ha
        self.lis = lis

    def tearDown(self):
        L = self.L
        L.log, L.spotify_echo.pending, L.ensure_wallpanel_front, L.navigate_verified = self.saved

    def test_day_spoken_not_cached(self):
        run(self.lis.handle("what's on tomorrow"))
        self.assertEqual(self.said, [("Tomorrow you have one thing: Thanksgiving day at 2:30 pm.", False)])
        self.assertEqual(self.ha_asked, [])

    def test_when_without_event_goes_to_ha(self):
        run(self.lis.handle("when is the timer done"))
        self.assertEqual(self.said, [])
        self.assertEqual(self.ha_asked, ["when is the timer done"])

    def test_kill_switch(self):
        self.lis.agenda = None                          # ECHO_AGENDA=off
        run(self.lis.handle("what's on tomorrow"))
        self.assertEqual(self.said, [])
        self.assertEqual(self.ha_asked, ["what's on tomorrow"])

    def test_show_puts_the_week_in_the_fragment(self):
        run(self.lis.handle("show my calendar"))
        self.assertEqual(len(self.navs), 1)
        url = self.navs[0]
        self.assertTrue(url.startswith(self.L.HA + "/agenda.html?v=1#"), url)
        frag = url.split("#", 1)[1]
        data = json.loads(base64.urlsafe_b64decode(frag + "=" * (-len(frag) % 4)))
        self.assertEqual(data["days"][1]["i"], [{"t": "2:30 pm", "s": "Thanksgiving day"}])
        self.assertNotIn("/", frag)                    # navigate_verified matches the page name by the last '/'
        self.assertEqual(self.said[-1][0], "Here is the calendar.")


class TestPage(unittest.TestCase):
    def test_page(self):
        with open(PAGE) as f:
            h = f.read()
        self.assertRegex(h, r'voice-overlay\.js\?v=\d+" data-tap="1"')
        self.assertNotIn("innerHTML = d.", h)
        self.assertIn("esc(items[i].s)", h)            # event text is escaped
        self.assertIn("hashchange", h)
        for px in __import__("re").findall(r"font(?:-size)?:[^;]*?(\d+)px", h):
            self.assertGreaterEqual(int(px), 16)


if __name__ == "__main__":
    unittest.main(verbosity=1)
