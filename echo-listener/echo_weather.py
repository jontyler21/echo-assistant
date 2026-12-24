#!/usr/bin/env python3
"""Outdoor weather questions in any wording: day, part of day and topic, answered from
Home Assistant's weather.home (met.no; hourly 48 h, daily 6 days).

A sentence is taken only when EVERY word is weather vocabulary, so cooking, music, indoor and general questions
fall through. Bare "what's the temperature" / "how humid is it" stay with HA (indoor readings).
ECHO_WEATHER=off turns it off. Tests: python3 test_weather.py
"""
from __future__ import annotations

import datetime as dt
import os
import re

ENTITY = os.environ.get("ECHO_WEATHER_ENTITY", "weather.home")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
PARTS = {"morning": (6, 12), "afternoon": (12, 18), "evening": (17, 22), "tonight": (18, 30), "night": (18, 30)}

_TOPICS = (  # first match wins
    ("rain", r"rain\w*|umbrella|showers?|wet|drizzl\w*|pour\w*"),
    ("snow", r"snow\w*|sleet\w*|ice|icy"),
    ("storm", r"storm\w*|thunder\w*|lightning"),
    ("jacket", r"jacket|coat|sweater|hoodie"),
    ("wind", r"wind\w*|breez\w*"),
    ("humidity", r"humid\w*|muggy"),
    ("high", r"high"),
    ("low", r"low"),
    ("temp", r"temperature|hot|cold|warm|chilly|cool|freez\w*|degrees"),
    ("general", r"weather\w*|forecast|sunny|cloudy|clear|nice"),
)
_FILLER = set("""a an and any anything are at be bring by can chance could day do does during expect expected feel feeling
 for gonna get getting give going have hey hows how i if in is it its later like look looking me much need next
 now of on or out outdoor outdoors outside please right should show supposed take tell than the there theres this
 to we wear what whats when whens will with would rest week weekend today todays tonight tomorrow tomorrows morning
 afternoon evening night""".split()) | set(DAYS) | {d + "s" for d in DAYS}
_STARTS = ("what", "whats", "how", "hows", "will", "is", "are", "do", "does", "should", "can", "could", "would",
           "when", "whens", "tell", "give", "show", "any", "weather", "forecast", "hey")
_BARE_HA = re.compile(r"(whats|what is) the temperature|temperature|(how (warm|cold|hot|humid) is it)|(whats|what is) the humidity|humidity")


def enabled() -> bool:
    return os.environ.get("ECHO_WEATHER", "on").strip().lower() not in ("0", "off", "false", "no")


def parse(text: str):
    """{topic, day, part, weekend, when} or None when this is not an outdoor weather question."""
    t = re.sub(r"[’']", "", text.lower())
    words = re.findall(r"[a-z]+|\d+", t)
    if not words or words[0] not in _STARTS or _BARE_HA.fullmatch(" ".join(words)):
        return None
    topic = next((name for name, rx in _TOPICS if any(re.fullmatch(rx, w) for w in words)), None)
    if topic is None or not all(w in _FILLER or any(re.fullmatch(rx, w) for _, rx in _TOPICS) for w in words):
        return None
    if topic in ("high", "low") and not {"today", "todays", "tomorrow", "tomorrows", "tonight", "the", *DAYS} & set(words):
        return None
    day = None
    if {"today", "todays", "tonight"} & set(words) or "this" in words and set(PARTS) & set(words):
        day = "today"
    if {"tomorrow", "tomorrows"} & set(words):
        day = "tomorrow"
    for d in DAYS:
        if d in words or d + "s" in words:
            day = d
    return {"topic": topic, "day": day, "part": next((p for p in PARTS if p in words), None),
            "weekend": "weekend" in words, "now": bool({"raining", "snowing", "pouring", "drizzling"} & set(words)),
            "when": words[0] in ("when", "whens")}


def _local(s: str, tz) -> dt.datetime:
    return dt.datetime.fromisoformat(s).astimezone(tz)


def _cond(c: str) -> str:
    return {"partlycloudy": "partly cloudy", "clear-night": "clear", "lightning-rainy": "thunderstorms",
            "lightning": "lightning", "snowy-rainy": "sleet", "windy-variant": "windy", "pouring": "pouring rain",
            "exceptional": "unusual weather", "fog": "foggy"}.get(c, c)


def _wet(h) -> bool:
    return (h.get("precipitation") or 0) > 0 or h.get("condition") in ("rainy", "pouring", "lightning-rainy", "snowy-rainy")


def _hm(t: dt.datetime) -> str:
    return "midnight" if t.hour == 0 else "noon" if t.hour == 12 else f"{(t.hour % 12) or 12} {'AM' if t.hour < 12 else 'PM'}"


def _clock(t: dt.datetime, now: dt.datetime) -> str:
    s = _hm(t)
    off = (t.date() - now.date()).days
    return s if off == 0 else f"{s} {'tomorrow' if off == 1 else t.strftime('%A')}"


def _spell(hours, now, match):
    """(start, end) of the first run of matching hours, or None."""
    for i, (t, h) in enumerate(hours):
        if match(h):
            end = t + dt.timedelta(hours=1)
            for t2, h2 in hours[i + 1:]:
                if not match(h2) or t2 != end:
                    break
                end = t2 + dt.timedelta(hours=1)
            return t, end
    return None


def _n(x) -> int:
    return int(round(float(x)))


def _day_line(name, d) -> str:
    low = f", low {_n(d['templow'])}" if d.get("templow") is not None else ""
    wet = ", with some rain" if _wet(d) else ""
    return f"{name}: {_cond(d['condition'])}, high {_n(d['temperature'])}{low}{wet}."


def answer(q, now: dt.datetime, current: dict, hourly: list, daily: list) -> str:
    """now is timezone-aware; current = {condition, temperature, humidity, wind_speed}."""
    tz, today = now.tzinfo, now.date()
    days = {_local(d["datetime"], tz).date(): d for d in daily}
    hours = [(_local(h["datetime"], tz), h) for h in hourly]
    hours = [(t, h) for t, h in hours if t + dt.timedelta(hours=1) > now]
    topic, day, part = q["topic"], q["day"], q["part"]

    if q["weekend"]:
        end = today + dt.timedelta(days=6 - today.weekday())
        lines = [_day_line("Today" if d == today else d.strftime("%A"), x) for d, x in sorted(days.items())
                 if d.weekday() >= 5 and today <= d <= end]
        if not lines:
            return "I don't have the weekend forecast yet."
        if topic == "rain" and not any(_wet(x) for d, x in days.items() if d.weekday() >= 5 and today <= d <= end):
            return "No rain expected this weekend."
        return " ".join(lines)

    if q["now"] and not q["when"] and day is None and part is None and topic in ("rain", "snow"):
        word = "raining" if topic == "rain" else "snowing"
        wet = current["condition"] in (("rainy", "pouring", "lightning-rainy", "snowy-rainy") if topic == "rain"
                                       else ("snowy", "snowy-rainy"))
        return f"Yes, it's {word} right now." if wet else f"No, it isn't {word} right now."

    if q["when"] and topic in ("rain", "snow", "storm"):
        match = {"rain": _wet, "snow": lambda h: h["condition"].startswith("snowy"),
                 "storm": lambda h: h["condition"].startswith("lightning")}[topic]
        word = {"rain": "Rain", "snow": "Snow", "storm": "Storms"}[topic]
        s = _spell(hours, now, match)
        if s:
            return f"{word} {'are' if topic == 'storm' else 'is'} expected from {_clock(max(s[0], now), now)} to {_clock(s[1], now)}."
        later = [d for d, x in sorted(days.items()) if d > today + dt.timedelta(days=1) and match(x)]
        if later:
            return f"{word} {'are' if topic == 'storm' else 'is'} possible {later[0].strftime('%A')}."
        return f"No {word.lower()} in the forecast I have."

    if day is None and part is None and topic in ("temp", "wind", "humidity", "general", "storm", "snow", "rain", "jacket"):
        future = topic in ("jacket",) or "rain" == topic
        if not future:
            temp, cond = _n(current["temperature"]), _cond(current["condition"])
            if topic == "wind" and current.get("wind_speed") is not None:
                return f"The wind is {_n(current['wind_speed'])} miles an hour right now."
            if topic == "humidity" and current.get("humidity") is not None:
                return f"Outside humidity is {_n(current['humidity'])} percent."
            return f"It's {temp} degrees outside and {cond}."

    if day is None:
        want = today
    elif day in ("today", "tomorrow"):
        want = today + dt.timedelta(days=day == "tomorrow")
    else:
        want = today + dt.timedelta(days=(DAYS.index(day) - today.weekday()) % 7)
    label = "today" if want == today else "tomorrow" if want == today + dt.timedelta(days=1) else "on " + want.strftime("%A")
    when = label if part is None else {"tonight": "tonight", "night": f"{label} night"}.get(part, f"{label} {part}")
    when = when.replace("today morning", "this morning").replace("today afternoon", "this afternoon").replace(
        "today evening", "this evening").replace("today night", "tonight")

    lo, hi = PARTS.get(part, (0, 24))
    start = dt.datetime.combine(want, dt.time(), tz)
    a, b = start + dt.timedelta(hours=lo), start + dt.timedelta(hours=hi)
    window = [(t, h) for t, h in hours if a <= t < b]
    full = bool(window) and window[-1][0] >= b - dt.timedelta(hours=1)  # hourly data reaches the end of it
    info = days.get(want)
    if not full:
        window = []
        if info is None:
            last = max(days) if days else today
            return f"I only have the forecast through {last.strftime('%A')}."
        if part is not None:
            if b <= now:
                return f"{when.capitalize()} has already passed."
            when = label
    temps = [h["temperature"] for _, h in window] or [info["temperature"], info.get("templow", info["temperature"])]
    high, low = _n(max(temps)), _n(min(temps))
    if part is None and info is not None:  # the daily figures cover hours already gone
        high, low = _n(info["temperature"]), _n(info.get("templow", low))
    rows = [h for _, h in window] or [info]
    When = when[0].upper() + when[1:]

    if topic in ("rain", "snow", "storm"):
        match = {"rain": _wet, "snow": lambda h: h["condition"].startswith("snowy"),
                 "storm": lambda h: h["condition"].startswith("lightning")}[topic]
        word = {"rain": "rain", "snow": "snow", "storm": "storms"}[topic]
        if not any(match(h) for h in rows):
            return f"No, no {word} expected {when}."
        s = _spell(window, now, match)
        span = f", from about {_hm(max(s[0], now))} to {_hm(s[1])}" if s else ""
        return f"Yes, {word} {'are' if topic == 'storm' else 'is'} expected {when}{span}."
    if topic == "jacket":
        advice = "Yes, take a coat" if low < 50 else "A light jacket would be good" if low < 65 else "No, you won't need a jacket"
        extra = " Bring an umbrella too." if any(_wet(h) for h in rows) else ""
        return f"{advice}. {When} it gets down to {low}, up to {high}.{extra}"
    if topic == "high":
        return f"The high {when} is {high}."
    if topic == "low":
        return f"The low {when} is {low}."
    if topic == "temp":
        return f"{When} it will be between {low} and {high} degrees."
    if topic in ("wind", "humidity"):
        key = "wind_speed" if topic == "wind" else "humidity"
        vals = [h[key] for h in rows if h.get(key) is not None]
        if not vals:
            return f"I don't have the {topic} for {when}."
        return (f"{When} the wind gets up to {_n(max(vals))} miles an hour." if topic == "wind"
                else f"{When} humidity peaks at {_n(max(vals))} percent.")
    conds = [h["condition"] for h in rows]
    main = _cond(max(set(conds), key=conds.count))
    s = _spell(window, now, _wet)
    rain = (f" Rain from about {_hm(max(s[0], now))} to {_hm(s[1])}." if s
            else " Some rain is possible." if any(_wet(h) for h in rows) else "")
    return f"{When}: {main}, high {high}, low {low}.{rain}"


def handle(q, ha, now=None) -> str:
    """Sync (run in a thread). Never raises."""
    try:
        now = now or dt.datetime.now().astimezone()
        st = ha.state(ENTITY)
        current = dict(st["attributes"], condition=st["state"])
        if st["state"] in ("unavailable", "unknown"):
            raise ValueError("weather unavailable")

        def forecast(kind):
            r = ha.service("weather", "get_forecasts", {"entity_id": ENTITY, "type": kind}, response=True)
            return r["service_response"][ENTITY]["forecast"]

        return answer(q, now, current, forecast("hourly"), forecast("daily"))
    except Exception:  # noqa: BLE001  (spoken failure beats a made-up forecast)
        return "I can't get the weather right now."
