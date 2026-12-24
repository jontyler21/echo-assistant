#!/usr/bin/env python3
"""Listener-owned spoken reminders for the Echo Show 5 (S8).

"remind me to call the vet at 3 pm", "remind me tomorrow at 9 to take the trash out", "remind me in 20
minutes to move the laundry", "remind me tonight at 8 ...", "remind me Friday at noon ...",
"what are my reminders", "cancel the vet reminder", "cancel all reminders".

ReminderManager subclasses echo_timers.TimerManager, so it has the same machinery: state in
~/.local/share/echo-kitchen/reminders.json (atomic write, absolute due time, survives a restart; one that
came due while the listener was down is announced "from N minutes ago"), a spoken alert every 20 s until
"stop" or a tap on Talk, at most 5 minutes, music paused for it. Local time is ECHO_TZ (zoneinfo,
so the daylight-saving change is right: "tomorrow at 9" is 9 o'clock on the wall, not 24 h from now).

match(text) -> (intent, args) | (None, {}); intents: reminder.set / list / cancel / cancel_all.
parse_reminder(text, now_ts) -> {"due": ts, "text": str, "when": spoken phrase} or {"error": spoken sentence}.
ECHO_REMINDERS=off turns it off in the listener. Tests: python3 test_echo_reminders.py
"""
from __future__ import annotations

import datetime as dt
import os
import re
import time
import zoneinfo

import echo_timers
import voice_commands

TZNAME = os.environ.get("ECHO_TZ", "UTC")
DEFAULT_PATH = os.path.expanduser(os.environ.get("ECHO_REMINDERS_FILE", "~/.local/share/echo-kitchen/reminders.json"))
MAX_REMINDERS = 30
MAX_AHEAD = 366 * 24 * 3600
SAY_MAX = 6
INTENTS = frozenset({"reminder.set", "reminder.list", "reminder.cancel", "reminder.cancel_all"})

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HOUR_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
              "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
MIN_WORDS = {"fifteen": 15, "thirty": 30, "forty five": 45, "forty": 40, "twenty": 20, "ten": 10, "fifty": 50,
             "oh five": 5, "oh one": 1, "oh two": 2, "oh three": 3, "oh four": 4, "oh six": 6, "oh seven": 7,
             "oh eight": 8, "oh nine": 9, "twenty five": 25, "thirty five": 35, "fifty five": 55}

_HW = "|".join(HOUR_WORDS)
_MW = "|".join(sorted(MIN_WORDS, key=len, reverse=True))
_H = rf"(?:\d{{1,2}}|{_HW})"
_M = rf"(?:\d{{2}}|{_MW})"
_DUR = r"(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)"
IN_RE = re.compile(r"\bin (?P<d>(?:an? |half an? |[a-z0-9]+(?: [a-z0-9]+)? )(?:and a half )?" + _DUR +
                   r"(?: and (?:an? |[a-z0-9]+ )?(?:" + _DUR + r"|half))?)\b")
DAY_RE = re.compile(r"\b(?:(?P<pre>on|this|next) )?(?P<day>today|tonight|tomorrow(?: (?:morning|afternoon|evening|night))?"
                    r"|this (?:morning|afternoon|evening)|" + "|".join(WEEKDAYS) + r")\b(?: (?P<part>morning|afternoon|evening|night))?")
AT_RE = re.compile(r"\b(?:at|by|around) (?P<t>noon|midnight|(?P<h>" + _H + r")(?: (?P<m>" + _M + r"))?(?: ?(?P<ap>am|pm))?(?: o clock)?)\b")
APM_RE = re.compile(r"\b(?P<t>(?P<h>\d{1,2})(?: (?P<m>\d{2}))? ?(?P<ap>am|pm))\b")
LEAD_RE = re.compile(r"^(?:please )?(?:(?:set|create|add|make)(?: me)?(?: up)? (?:a |an |another )?reminder|remind(?:er)?(?: me)?|reminders?)\b ?")


def _norm(text: str) -> str:
    t = voice_commands.normalize(text)
    t = re.sub(r"\b([ap]) m\b", r"\1m", t)
    return t


def tz():
    return zoneinfo.ZoneInfo(TZNAME)


def _wall(d: dt.date, h: int, m: int) -> dt.datetime:
    """Local wall-clock time on date d, normalised through UTC (a time in the spring-forward gap moves forward)."""
    z = tz()
    x = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=z)
    return dt.datetime.fromtimestamp(x.timestamp(), z)


def fmt_clock(d: dt.datetime) -> str:
    if d.hour == 12 and d.minute == 0:
        return "noon"
    if d.hour == 0 and d.minute == 0:
        return "midnight"
    h = d.hour % 12 or 12
    return f"{h} {'AM' if d.hour < 12 else 'PM'}" if d.minute == 0 else f"{h}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def fmt_when(due_ts: float, now_ts: float) -> str:
    """'today at 3 PM' style, local time. Used in the confirmation and the list."""
    z = tz()
    due, now = dt.datetime.fromtimestamp(due_ts, z), dt.datetime.fromtimestamp(now_ts, z)
    days = (due.date() - now.date()).days
    c = fmt_clock(due)
    at = c if c in ("noon", "midnight") else c
    if days == 0:
        return f"today at {at}"
    if days == 1:
        return f"tomorrow at {at}"
    if 1 < days < 7:
        return f"on {due.strftime('%A')} at {at}"
    return f"on {due.strftime('%B')} {due.day} at {at}"


def _flip(text: str) -> str:
    """'call my mom' -> 'call your mom' (the reminder is read back to the person)."""
    for a, b in (("myself", "yourself"), ("my", "your"), ("mine", "yours")):
        text = re.sub(rf"\b{a}\b", b, text)
    text = re.sub(r"\bme\b", "you", text)
    text = re.sub(r"\bi am\b", "you are", text)
    text = re.sub(r"\bi\b", "you", text)
    return text


def _hour24(h: int, ap, day_kind: str, minute: int, due_day, now_dt):
    """Candidate hours (24 h) for a spoken hour with no am/pm. -> list of hours, best first."""
    if h > 12 or h == 0:
        return [h % 24]
    if ap:
        return [(h % 12) + (12 if ap == "pm" else 0)]
    if h == 12:
        return [12]
    if day_kind in ("evening", "afternoon", "night", "tonight"):
        return [h + 12]
    if day_kind == "morning":
        return [h]
    if day_kind == "future":          # tomorrow / weekday: 7-11 am, 1-6 pm
        return [h] if 7 <= h <= 11 else [h + 12]
    return [h, h + 12]                # today / unspecified: earliest one still ahead


def parse_reminder(text: str, now_ts: float | None = None) -> dict:
    now_ts = time.time() if now_ts is None else now_ts
    z = tz()
    now = dt.datetime.fromtimestamp(now_ts, z)
    t = _norm(text)
    t = LEAD_RE.sub("", t, count=1).strip()
    # --- in <duration>
    m = IN_RE.search(t)
    if m:
        sec = voice_commands.parse_timer_duration(m.group("d"))
        if sec:
            rest = (t[:m.start()] + " " + t[m.end():])
            body = _clean_text(rest)
            if not body:
                return {"error": "Remind you to do what?"}
            return {"due": now_ts + sec, "text": body, "when": "in " + echo_timers.fmt_dur(sec)}
    # --- day + clock time
    day = DAY_RE.search(t)
    spans = []
    day_kind, target_date, nxt = "none", now.date(), False
    if day:
        spans.append(day.span())
        d, part = day.group("day"), day.group("part") or ""
        if d.startswith("tomorrow"):
            target_date = now.date() + dt.timedelta(days=1)
            day_kind = (d.split()[1] if " " in d else part) or "future"
            if day_kind not in ("morning", "afternoon", "evening", "night"):
                day_kind = "future"
        elif d == "today":
            day_kind = part or "today"
        elif d == "tonight":
            day_kind = "tonight"
        elif d.startswith("this "):
            day_kind = d.split()[1]
        else:
            wd = WEEKDAYS.index(d)
            ahead = (wd - now.weekday()) % 7
            nxt = day.group("pre") == "next"
            target_date = now.date() + dt.timedelta(days=ahead)
            day_kind = {"morning": "morning", "afternoon": "afternoon", "evening": "evening", "night": "night"}.get(part, "weekday")
            if ahead == 0 and nxt:
                target_date += dt.timedelta(days=7)
    at = AT_RE.search(t) or APM_RE.search(t)
    if at:
        spans.append(at.span())
    if not at and not day:
        return {"error": "When? Say, remind me at three pm to call the vet."}
    # clock
    if at and at.group("t") in ("noon", "midnight"):
        hours, minute, ap = [12 if at.group("t") == "noon" else 0], 0, None
    elif at:
        hs = at.group("h")
        h = int(hs) if hs.isdigit() else HOUR_WORDS[hs]
        ms = at.group("m")
        minute = 0 if not ms else int(ms) if ms.isdigit() else MIN_WORDS[ms]
        if minute > 59 or h > 24:
            return {"error": "I did not catch the time."}
        ap = at.group("ap")
        k = day_kind if day_kind != "weekday" else "future"
        hours = _hour24(h, ap, k, minute, target_date, now)
    else:                                             # a day with no time: a plain default, said back
        default = {"morning": 9, "afternoon": 15, "evening": 20, "night": 20, "tonight": 20}.get(day_kind, 9)
        hours, minute = [default], 0
    due = None
    for extra in (0, 7 if day_kind == "weekday" else 1):   # already past: the next day (or week) it fits
        cands = [_wall(target_date + dt.timedelta(days=extra), h, minute) for h in hours]
        future = [c for c in cands if c.timestamp() > now_ts + 5]
        if future:
            due = min(future, key=lambda c: c.timestamp())
            break
    if due is None:
        return {"error": "I did not catch the time."}
    if due.timestamp() - now_ts > MAX_AHEAD:
        return {"error": "That is too far away."}
    rest = t
    for a, b in sorted(spans, reverse=True):
        rest = rest[:a] + " " + rest[b:]
    body = _clean_text(rest)
    if not body:
        return {"error": "Remind you to do what?"}
    return {"due": due.timestamp(), "text": body, "when": fmt_when(due.timestamp(), now_ts)}


def _clean_text(rest: str) -> str:
    rest = " ".join(rest.split())
    rest = re.sub(r"^(?:please )?(?:to |that |about |for )+", "", rest)
    rest = re.sub(r"(?: (?:to|that|and|on|at|by|in|for|around))+$", "", rest).strip()
    rest = re.sub(r"^(?:to |that )+", "", rest)
    return _flip(rest)[:160]


# ------------------------------------------------------------------ phrases
REM_NAME = r"(?:(?:the|my|our) )?(?:(?P<name>[a-z0-9 ]+?) )?reminders?"
_LIST_RES = [
    re.compile(r"(?:what|which)(?: are| is)?(?: all)?(?: my| the| our)? reminders?(?: do i have| have i| are set| are there| did i set| i have)?(?: set| today| left)?"),
    re.compile(r"(?:what|which) reminders (?:do i have|have i got|are (?:set|there|coming up)|did i set)"),
    re.compile(r"(?:list|show|read|check|tell me)(?: me)?(?: all)?(?: of)?(?: my| the| our)? reminders?"),
    re.compile(r"(?:do i have|have i got|are there)(?: any)?(?: more)? reminders?(?: set| today)?"),
    re.compile(r"(?:any|upcoming|my) reminders?"),
]
_CANCEL_ALL = re.compile(r"(?:cancel|clear|delete|remove)(?: all| every)(?: of)?(?: my| the| our)? reminders?|(?:cancel|clear|delete|remove) (?:my |the |our )reminders")
_CANCEL = re.compile(r"(?:cancel|delete|remove|clear|forget|never mind|dismiss)(?: about)? (?:the |my |our )?(?:(?P<name>[a-z0-9 ]+?) )?reminder(?: (?:about|for|to) (?P<name2>[a-z0-9 ]+))?")


def match(text: str):
    t = _norm(text)
    if not t:
        return None, {}
    if _CANCEL_ALL.fullmatch(t):
        return "reminder.cancel_all", {}
    m = _CANCEL.fullmatch(t)
    if m:
        name = (m.group("name") or m.group("name2") or "").strip()
        return "reminder.cancel", {"name": re.sub(r"^(?:the|my|our) ", "", name) or None}
    for r in _LIST_RES:
        if r.fullmatch(t):
            return "reminder.list", {}
    if LEAD_RE.match(t) and (t.startswith("remind") or t.split()[0] in ("set", "create", "add", "make", "please")) \
            and re.match(r"(?:please )?(?:remind|(?:set|create|add|make)(?: me)?(?: up)? (?:a |an |another )?reminder)", t):
        return "reminder.set", {"text": text}
    return None, {}


# ------------------------------------------------------------------ the manager
class ReminderManager(echo_timers.TimerManager):
    """Reminders as timers with a text: a timer row's `name` is the reminder text, `end` is the due time."""

    def __init__(self, path=None, **kw):
        super().__init__(path=path or DEFAULT_PATH, **kw)

    def add_reminder(self, due_ts, text) -> dict:
        now = self.clock()
        t = {"id": self.next_id, "name": text, "end": float(due_ts), "total": int(max(0, due_ts - now)),
             "state": "running", "created": now}
        self.next_id += 1
        self.timers.append(t)
        self._save()
        return t

    def pending(self):
        return self.list_running()

    def find(self, name):
        if not name:
            return None
        n = name.lower().strip()
        for t in self.timers:
            if n == t["name"].lower():
                return t
        for t in self.timers:
            if n in t["name"].lower():
                return t
        words = [w for w in n.split() if len(w) > 2]
        for t in self.timers:
            if words and all(w in t["name"].lower() for w in words):
                return t
        import difflib
        close = difflib.get_close_matches(n, [t["name"].lower() for t in self.timers], n=1, cutoff=0.6)
        return next((t for t in self.timers if t["name"].lower() == close[0]), None) if close else None

    def handle(self, intent, args) -> str:
        now = self.clock()
        if intent == "reminder.set":
            r = parse_reminder(args.get("text", ""), now)
            if "error" in r:
                return r["error"]
            if len(self.timers) >= MAX_REMINDERS:
                return "That is too many reminders. Cancel one first."
            self.add_reminder(r["due"], r["text"])
            return f"Okay. I will remind you to {r['text']} {r['when']}."
        if intent == "reminder.list":
            run = self.pending()
            if not run:
                return "You have no reminders."
            head = "You have 1 reminder." if len(run) == 1 else f"You have {len(run)} reminders."
            items = [f"{t['name'][:1].upper()}{t['name'][1:]}, {fmt_when(t['end'], now)}." for t in run[:SAY_MAX]]
            more = f" And {len(run) - SAY_MAX} more." if len(run) > SAY_MAX else ""
            return " ".join([head] + items) + more
        if intent == "reminder.cancel":
            name = args.get("name")
            run = self.pending()
            if not name:
                if len(run) == 1:
                    t = run[0]
                elif not run:
                    return "You have no reminders."
                else:
                    return "Which reminder? " + ", ".join(t["name"] for t in run[:4]) + "."
            else:
                t = self.find(name)
                if t is None:
                    return f"I have no {name} reminder."
            self.cancel(t)
            return f"Canceled the reminder to {t['name']}."
        if intent == "reminder.cancel_all":
            n = self.cancel_all()
            return "All reminders canceled." if n else "You have no reminders."
        return ""

    def _alert_text(self, rs) -> str:
        now = self.clock()
        if len(rs) == 1:
            t = rs[0]
            late = now - t["end"]
            if t.get("late") and late >= 60 and not t.get("said"):
                return f"Reminder, from {echo_timers.fmt_dur(late)} ago: {t['name']}."
            return f"Reminder: {t['name']}."
        return "Reminders: " + ". ".join(t["name"] for t in rs[:SAY_MAX]) + "."

    def ctx(self) -> dict:
        c = super().ctx()
        c["sleep_timer"] = False
        return c
