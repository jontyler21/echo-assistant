#!/usr/bin/env python3
"""Weather questions: what is taken, what is left alone, and the answers. No network. Run: python3 test_weather.py"""
import datetime as dt
import unittest

import echo_weather as W

TZ = dt.timezone(dt.timedelta(hours=-6))
NOW = dt.datetime(2026, 12, 5, 14, 30, tzinfo=TZ)   # a Saturday


def hour(i, **k):
    t = NOW.replace(minute=0) + dt.timedelta(hours=i)
    return dict({"datetime": t.isoformat(), "condition": "sunny", "temperature": 70, "precipitation": 0.0,
                 "wind_speed": 10, "humidity": 50}, **k)


def day(i, **k):
    t = NOW.replace(hour=12, minute=0) + dt.timedelta(days=i)
    return dict({"datetime": t.isoformat(), "condition": "sunny", "temperature": 80, "templow": 60,
                 "precipitation": 0.0, "wind_speed": 12, "humidity": 40}, **k)


# rain tomorrow 14:00-17:00 (hours 24..26 after 14:00 today)
HOURLY = [hour(i, **({"condition": "rainy", "precipitation": 0.1, "temperature": 45} if 24 <= i <= 26 else {})) for i in range(48)]
DAILY = [day(0), day(1, precipitation=0.2), day(2), day(3, condition="rainy", temperature=55, templow=40), day(4), day(5)]
CUR = {"condition": "partlycloudy", "temperature": 80.4, "humidity": 75, "wind_speed": 15.4}


def ask(text):
    q = W.parse(text)
    return None if q is None else W.answer(q, NOW, CUR, HOURLY, DAILY)


class Parse(unittest.TestCase):
    def test_natural_wordings_are_taken(self):
        for s in ("Do I need an umbrella?", "Do I need a jacket?", "What's the weather Tuesday?", "What's the weather tonight?",
                  "Will it rain this afternoon?", "When is it going to rain?", "How windy is it outside?",
                  "What's the weather going to be like today?", "Is it cold out?", "Hows the weather looking tomorrow",
                  "What's the high today?", "Is it raining?", "Tell me the weather", "Weather tomorrow",
                  "What's it going to be like tomorrow, weather?", "Is it going to rain this weekend?"):
            self.assertIsNotNone(W.parse(s), s)

    def test_other_requests_are_left_alone(self):
        for s in ("play Purple Rain", "add umbrella to the shopping list", "remind me to bring a jacket tomorrow",
                  "how hot should the oven be", "what's the temperature upstairs", "what's the temperature",
                  "how humid is it", "is it hot in here", "set the temperature to 70", "turn on the TV",
                  "what's the difference between weather and climate", "what's the high score", "how high is Everest",
                  "how are you today", "what's on tomorrow", "is the tv on", "turn down the living room"):
            self.assertIsNone(W.parse(s), s)


class Answer(unittest.TestCase):
    def test_umbrella_with_times(self):
        self.assertEqual(ask("Do I need an umbrella tomorrow afternoon?"),
                         "Yes, rain is expected tomorrow afternoon, from about 2 PM to 5 PM.")
        self.assertEqual(ask("Will it rain tomorrow morning?"), "No, no rain expected tomorrow morning.")

    def test_when(self):
        self.assertEqual(ask("When is it going to rain?"), "Rain is expected from 2 PM tomorrow to 5 PM tomorrow.")
        self.assertEqual(ask("When will it snow?"), "No snow in the forecast I have.")

    def test_now(self):
        self.assertEqual(ask("Is it raining?"), "No, it isn't raining right now.")
        self.assertEqual(W.answer(W.parse("is it raining"), NOW, dict(CUR, condition="rainy"), HOURLY, DAILY),
                         "Yes, it's raining right now.")
        self.assertEqual(ask("Is it cold out?"), "It's 80 degrees outside and partly cloudy.")
        self.assertEqual(ask("How windy is it outside?"), "The wind is 15 miles an hour right now.")

    def test_days(self):
        self.assertEqual(ask("What's the weather Tuesday?"), "On Tuesday: rainy, high 55, low 40. Some rain is possible.")
        self.assertEqual(ask("What's the high today?"), "The high today is 80.")
        self.assertEqual(ask("What's the weather Friday?"), "I only have the forecast through Thursday.")

    def test_jacket(self):
        self.assertEqual(ask("Do I need a jacket Tuesday?"),
                         "Yes, take a coat. On Tuesday it gets down to 40, up to 55. Bring an umbrella too.")

    def test_weekend_and_past(self):
        self.assertTrue(ask("What's the weather this weekend?").startswith("Today: sunny, high 80, low 60. Sunday:"))
        self.assertEqual(ask("Did it rain this morning?"), None)
        self.assertEqual(ask("Will it rain this morning?"), "This morning has already passed.")

    def test_failure_is_said_not_guessed(self):
        class Bad:
            def state(self, e):
                raise OSError
        self.assertEqual(W.handle(W.parse("is it raining"), Bad()), "I can't get the weather right now.")


if __name__ == "__main__":
    unittest.main()
