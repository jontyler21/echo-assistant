"""Agenda from the owner's shared Google calendar, for "what's my day look like" and friends.

Path: Google's secret iCal address -> Home Assistant's Remote Calendar integration (entity calendar.family,
added once by echo-ops/agenda-20261125/add_ha_calendar.py; HA parses RRULE/EXDATE/RECURRENCE-ID/all-day/
time zones with the `ical` package, checked against a DST-week synthetic feed) -> this module reads the
events over HA's REST API (GET /api/calendars/<entity>) and builds the spoken sentences LOCALLY: event
text never goes to Claude. The secret address lives only in HA's config entry and in
~/.config/echo-calendar/family.url; this module never sees it.

Refresh: HA refreshes the feed by itself only once a day, so before answering we ask HA to refresh it
(homeassistant.update_entity) at most every REFRESH_S (300 s). If Google cannot be reached HA marks the
entity unavailable but still serves the last events; then the answer starts "As of <time>," with the time
of our last good refresh. The last good copy is also kept on disk (CACHE_FILE, mode 600) so a listener
restart while Google or HA is down still has an answer.
Kill switch: ECHO_AGENDA=off in the listener's env (the phrases then go to HA / Claude as before).
"""
import datetime as dt
import difflib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ENTITY = os.environ.get("ECHO_AGENDA_ENTITY", "calendar.family")
REFRESH_S = float(os.environ.get("ECHO_AGENDA_REFRESH_S", "300"))   # ask Google (through HA) at most this often
STALE_S = 15 * 60          # older than this (because refreshing failed) -> "As of <time>, ..."
LOOKAHEAD_DAYS = 62        # "when is X" / "what's next" look this far ahead
MAX_SPOKEN = 5             # read at most this many, then "and N more"
TZ = ZoneInfo(os.environ.get("ECHO_AGENDA_TZ", "UTC"))
CACHE_FILE = os.path.expanduser(os.environ.get("ECHO_AGENDA_CACHE", "~/.local/share/echo-agenda/cache.json"))

# voice_commands intents this module answers
INTENTS = frozenset({"agenda.day", "agenda.week", "agenda.next", "agenda.when", "agenda.show"})
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
NUMBER_NAMES = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


class NotSetUp(Exception):
    pass


# ------------------------------------------------------------------ events
class Event:
    __slots__ = ("title", "start", "end", "all_day")

    def __init__(self, title, start, end, all_day):
        self.title, self.start, self.end, self.all_day = title, start, end, all_day

    # all-day: start/end are dates (end exclusive); timed: aware datetimes in TZ
    def on_day(self, d: dt.date) -> bool:
        if self.all_day:
            return self.start <= d < self.end
        s = dt.datetime.combine(d, dt.time(0), TZ)
        e = dt.datetime.combine(d + dt.timedelta(days=1), dt.time(0), TZ)
        return self.start < e and self.end > s

    def sort_key(self):
        if self.all_day:
            return (dt.datetime.combine(self.start, dt.time(0), TZ), 0, self.title)
        return (self.start, 1, self.title)

    def to_json(self):
        return {"title": self.title, "all_day": self.all_day,
                "start": self.start.isoformat(), "end": self.end.isoformat()}

    @classmethod
    def from_json(cls, j):
        if j["all_day"]:
            return cls(j["title"], dt.date.fromisoformat(j["start"]), dt.date.fromisoformat(j["end"]), True)
        return cls(j["title"], dt.datetime.fromisoformat(j["start"]).astimezone(TZ),
                   dt.datetime.fromisoformat(j["end"]).astimezone(TZ), False)


def parse_ha_events(items) -> list:
    """HA's GET /api/calendars/<entity> list -> [Event], sorted."""
    out = []
    for it in items or []:
        title = " ".join(str(it.get("summary") or "Untitled event").split())
        s, e = it.get("start") or {}, it.get("end") or {}
        try:
            if "date" in s:
                sd = dt.date.fromisoformat(s["date"])
                ed = dt.date.fromisoformat(e["date"]) if "date" in e else sd + dt.timedelta(days=1)
                out.append(Event(title, sd, max(ed, sd + dt.timedelta(days=1)), True))
            else:
                sd = dt.datetime.fromisoformat(s["dateTime"]).astimezone(TZ)
                ed = dt.datetime.fromisoformat(e.get("dateTime") or s["dateTime"]).astimezone(TZ)
                out.append(Event(title, sd, max(ed, sd), False))
        except (KeyError, ValueError, TypeError):
            continue
    return sorted(out, key=Event.sort_key)


# ------------------------------------------------------------------ words
def say_time(t: dt.datetime) -> str:
    if t.hour == 12 and t.minute == 0:
        return "noon"
    if t.hour == 0 and t.minute == 0:
        return "midnight"
    h = t.hour % 12 or 12
    return f"{h} {'am' if t.hour < 12 else 'pm'}" if t.minute == 0 else f"{h}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"


def say_day(d: dt.date, today: dt.date) -> str:
    n = (d - today).days
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    if 1 < n < 7:
        return WEEKDAYS[d.weekday()].capitalize()
    return f"{WEEKDAYS[d.weekday()].capitalize()}, {d.strftime('%B')} {d.day}"


def _count(n, word):
    return f"{NUMBER_NAMES[n] if n < len(NUMBER_NAMES) else n} {word}{'' if n == 1 else 's'}"


def _join(parts):
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


def _item(ev: Event, d: dt.date) -> str:
    """'Dentist at 9 am' / 'Trash day, all day' / 'Late movie until 1 am' (began before this day)."""
    if ev.all_day:
        return f"{ev.title}, all day"
    day_start = dt.datetime.combine(d, dt.time(0), TZ)
    if ev.start < day_start:
        return f"{ev.title} until {say_time(ev.end)}" if ev.end.date() == d else f"{ev.title}, all day"
    return f"{ev.title} at {say_time(ev.start)}"


def _list(items, limit=MAX_SPOKEN):
    if len(items) > limit:
        return ", ".join(items[:limit]) + f", and {len(items) - limit} more"
    return _join(items)


def day_reply(events, d: dt.date, now: dt.datetime) -> str:
    today = now.date()
    word = say_day(d, today)
    on = [e for e in events if e.on_day(d)]
    if d == today:
        left = [e for e in on if e.all_day or e.end > now]
        if not on:
            return "Nothing on the calendar today."
        if not left:
            return "Nothing else on the calendar today."
        on = left
    if not on:
        return f"Nothing on the calendar {word if word in ('today', 'tomorrow') else 'on ' + word}."
    lead = word.capitalize() if word in ("today", "tomorrow") else f"On {word}"
    return f"{lead} you have {_count(len(on), 'thing')}: {_list([_item(e, d) for e in on])}."


def week_reply(events, now: dt.datetime) -> str:
    today = now.date()
    parts, total = [], 0
    for i in range(7):
        d = today + dt.timedelta(days=i)
        if i == 0:   # today: what is left, including anything under way
            on = [e for e in events if e.on_day(d) and (e.all_day or e.end > now)]
        else:        # later days: what begins that day (a multi-day event is said once)
            on = [e for e in events if (e.start if e.all_day else e.start.date()) == d]
        for e in on:
            total += 1
            if total <= MAX_SPOKEN:
                parts.append((d, _item(e, d)))
    if not total:
        return "Nothing on the calendar this week."
    by_day, order = {}, []
    for d, s in parts:
        if d not in by_day:
            by_day[d] = []
            order.append(d)
        by_day[d].append(s)
    said = "; ".join(f"{say_day(d, today).capitalize()}, {_join(by_day[d])}" for d in order)
    more = f"; and {total - MAX_SPOKEN} more" if total > MAX_SPOKEN else ""
    return f"This week you have {_count(total, 'thing')}. {said}{more}."


def upcoming(events, now: dt.datetime):
    """Events not yet begun (all-day: from tomorrow on), in order."""
    return [e for e in events if (e.start > now.date() if e.all_day else e.start > now)]


def when_phrase(e: Event, now: dt.datetime) -> str:
    today = now.date()
    if e.all_day:
        return f"{say_day(e.start, today)}, all day"
    return f"{say_day(e.start.date(), today)} at {say_time(e.start)}"


def next_reply(events, now: dt.datetime) -> str:
    cur = [e for e in events if not e.all_day and e.start <= now < e.end]
    up = upcoming(events, now)
    head = f"Right now: {cur[0].title}, until {say_time(cur[0].end)}. " if cur else ""
    if not up:
        return head + "Nothing else coming up on the calendar." if cur else "Nothing coming up on the calendar."
    e = up[0]
    return f"{head}Next up: {e.title}, {when_phrase(e, now)}."


STOP = {"the", "my", "a", "an", "our", "on", "calendar", "event", "appointment", "with", "of", "for", "is", "at"}


def _words(s):
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()]


def find(events, query: str, now: dt.datetime):
    """The first event from now on (or under way) whose title holds the query's words; None if none."""
    q = [w for w in _words(query) if w not in STOP]
    if not q:
        return None
    pool = [e for e in events if (e.end > now.date() if e.all_day else e.end > now)]
    for e in pool:
        tw = set(_words(e.title))
        if all(w in tw for w in q):
            return e
    for e in pool:   # STT slips: "thanks giving", "dennis" for "dentist"
        title = " ".join(w for w in _words(e.title) if w not in STOP)
        if difflib.SequenceMatcher(None, " ".join(q), title).ratio() >= 0.75 or \
                all(any(difflib.SequenceMatcher(None, w, t).ratio() >= 0.8 for t in title.split()) for w in q):
            return e
    return None


def when_reply(events, query: str, now: dt.datetime):
    """'Thanksgiving day is tomorrow at 2:30 pm.' or None (then the phrase goes on to HA / Claude)."""
    e = find(events, query, now)
    if e is None:
        return None
    if (not e.all_day and e.start <= now < e.end) or (e.all_day and e.start <= now.date() < e.end):
        return f"{e.title} is on now" + (f", until {say_time(e.end)}." if not e.all_day else ", all day.")
    return f"{e.title} is {when_phrase(e, now)}."


def page_payload(events, now: dt.datetime, as_of: str | None) -> dict:
    """Seven days for www/agenda.html (sent in the URL fragment: never to a server)."""
    today = now.date()
    days = []
    for i in range(7):
        d = today + dt.timedelta(days=i)
        items = []
        for e in events:
            if not e.on_day(d) or (i == 0 and not e.all_day and e.end <= now):
                continue
            if e.all_day:
                t = "All day"
            elif e.start < dt.datetime.combine(d, dt.time(0), TZ):
                t = "until " + say_time(e.end)
            else:
                t = say_time(e.start)
            items.append({"t": t, "s": e.title[:70]})
        days.append({"l": say_day(d, today).capitalize() if i < 2 else f"{WEEKDAYS[d.weekday()].capitalize()} {d.day}",
                     "i": items[:8], "m": max(0, len(items) - 8)})
    return {"now": now.strftime("%Y-%m-%dT%H:%M"), "asof": as_of, "days": days}


# ------------------------------------------------------------------ Home Assistant + cache
class Agenda:
    def __init__(self, ha_url, token_fn, log=print, now_fn=None, http=None, cache_file=CACHE_FILE):
        self.ha, self.token_fn, self.log = ha_url.rstrip("/"), token_fn, log
        self.now_fn = now_fn or (lambda: dt.datetime.now(TZ))
        self.http = http or self._http
        self.cache_file = cache_file
        self.events, self.as_of = None, None        # last good copy; as_of = aware datetime
        self.last_try = None                         # monotonic time of the last refresh attempt
        self.lock = threading.Lock()
        self._load()

    def _http(self, method, path, body=None, timeout=20):
        req = urllib.request.Request(self.ha + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + self.token_fn(),
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")

    def _load(self):
        try:
            with open(self.cache_file) as f:
                j = json.load(f)
            if j.get("entity") == ENTITY:
                self.events = [Event.from_json(e) for e in j["events"]]
                self.as_of = dt.datetime.fromisoformat(j["as_of"]).astimezone(TZ)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.cache_file), mode=0o700, exist_ok=True)
            tmp = self.cache_file + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"entity": ENTITY, "as_of": self.as_of.isoformat(),
                           "events": [e.to_json() for e in self.events]}, f)
            os.replace(tmp, self.cache_file)
        except OSError as e:
            self.log(f"agenda: cache not saved ({type(e).__name__})")

    def refresh(self, force=False):
        """Ask HA to re-read the feed (at most every REFRESH_S) and take its events. Never raises for a
        network problem: the cached copy stays. Raises NotSetUp when HA has no such calendar."""
        with self.lock:
            mono = time.monotonic()
            if not force and self.last_try is not None and mono - self.last_try < REFRESH_S and self.events is not None:
                return
            self.last_try = mono
            now = self.now_fn()
            start = dt.datetime.combine(now.date(), dt.time(0), TZ)
            end = start + dt.timedelta(days=LOOKAHEAD_DAYS)
            t0 = time.monotonic()
            try:
                self.http("POST", "/api/services/homeassistant/update_entity", {"entity_id": ENTITY})
                st = self.http("GET", f"/api/states/{ENTITY}", timeout=8)
                q = urllib.parse.urlencode({"start": start.isoformat(), "end": end.isoformat()})
                items = self.http("GET", f"/api/calendars/{ENTITY}?{q}")
            except urllib.error.HTTPError as e:
                if e.code in (400, 404):
                    raise NotSetUp(ENTITY) from e
                self.log(f"agenda: Home Assistant answered {e.code}; using the copy from {self._asof_text()}")
                return
            except Exception as e:   # HA down, timeout: keep the cached copy
                self.log(f"agenda: Home Assistant not reachable ({type(e).__name__}); using the copy from {self._asof_text()}")
                return
            state = (st or {}).get("state")
            fresh = parse_ha_events(items)
            if state == "unavailable":
                # Google not reachable: HA still serves its last copy, which may be newer than ours
                if self.events is None:
                    self.events = fresh
                self.log(f"agenda: Google calendar not reachable through HA; copy from {self._asof_text()}")
                return
            self.events, self.as_of = fresh, now
            self._save()
            self.log(f"agenda: refreshed, {len(fresh)} events in {LOOKAHEAD_DAYS} days ({(time.monotonic() - t0) * 1000:.0f} ms)")

    def _asof_text(self):
        return say_time(self.as_of) if self.as_of else "never"

    def as_of_words(self, now):
        """'2:15 pm' / 'Monday at 2:15 pm' / 'November 20' for the last good refresh, or None while fresh."""
        if self.as_of is None or (now - self.as_of).total_seconds() <= STALE_S:
            return None
        a = self.as_of
        if a.date() == now.date():
            return say_time(a)
        if (now.date() - a.date()).days < 7:
            return f"{WEEKDAYS[a.weekday()].capitalize()} at {say_time(a)}"
        return f"{a.strftime('%B')} {a.day}"

    def stale_prefix(self, now):
        if self.as_of is None:
            return "This may be out of date. "
        w = self.as_of_words(now)
        return f"As of {w}, " if w else ""

    def answer(self, intent: str, args: dict):
        """-> spoken text, or None when the phrase is not about this calendar (agenda.when without a match)."""
        try:
            self.refresh()
        except NotSetUp:
            return "The family calendar is not set up in Home Assistant yet."
        if self.events is None:
            return "I can not reach the calendar right now."
        now = self.now_fn()
        ev = self.events
        if intent == "agenda.day":
            day = args.get("day", "today")
            if day == "tomorrow":
                d = now.date() + dt.timedelta(days=1)
            elif day in WEEKDAYS:
                d = now.date() + dt.timedelta(days=(WEEKDAYS.index(day) - now.weekday()) % 7 or 7)
                if WEEKDAYS.index(day) == now.weekday():
                    d = now.date()
            else:
                d = now.date()
            text = day_reply(ev, d, now)
        elif intent == "agenda.week":
            text = week_reply(ev, now)
        elif intent == "agenda.next":
            text = next_reply(ev, now)
        elif intent == "agenda.when":
            text = when_reply(ev, args.get("title", ""), now)
            if text is None:
                return None
        else:
            return None
        pre = self.stale_prefix(now)
        if pre.startswith("As of") and text.split(" ", 1)[0] in ("Today", "Tomorrow", "Nothing", "Next", "This", "On", "Right"):
            text = text[0].lower() + text[1:]
        return pre + text

    def payload(self):
        """Data for the agenda page, or None when there is nothing to show."""
        try:
            self.refresh()
        except NotSetUp:
            return None
        if self.events is None:
            return None
        now = self.now_fn()
        return page_payload(self.events, now, self.as_of_words(now) if self.as_of else "unknown")
