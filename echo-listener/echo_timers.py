#!/usr/bin/env python3
"""Listener-owned kitchen timers and the music sleep timer for the Echo Show 5.

Home Assistant refuses timers from this device ("timers are not supported on this device"), so the
listener keeps them itself. Pure logic, nothing from the listener; the clock, the speaker, the
busy check, the music pause and the music duck are injected, so the tests run on a fake clock.

    tm = TimerManager(path, clock=time.time, speak=async_fn(text), busy=fn()->bool,
                      pause_music=fn(), duck_start=fn(), duck_end=fn())
    reply = tm.handle(intent, args)       # sync; intents below; reply is the sentence to speak ("" = silent)
    await tm.run()                        # background task: calls tick() every 0.5 s
    await tm.tick()                       # one step (tests call this with a fake clock)
    tm.ctx()                              # {"timer_alert": bool, "sleep_timer": bool} for voice_commands.match
    tm.snapshot()                         # list of dicts for a dashboard / cooking mode

Public API for cooking mode: set(seconds, name) -> Timer, add(seconds, name), cancel(name), cancel_all(),
find(name), left_text(name), list_running(), ack(), ringing().

Intents handled (see voice_commands.py): timer.set timer.add timer.cancel timer.cancel_all timer.left
timer.ack spotify.sleep_timer spotify.sleep_cancel.

State is kept in ~/.local/share/echo-kitchen/timers.json (atomic write) with an ABSOLUTE end time (wall
clock), so a restart loses nothing; a timer that ended while the listener was down is announced
("The pasta timer finished 2 minutes ago"). At the end: a spoken alert, repeated every ALERT_EVERY
seconds until ack() (the user says stop, or wakes / taps Talk) or ALERT_MAX seconds, music paused
for it through duck_start()/duck_end() (media_duck, as the wake word does).

ECHO_TIMERS=off turns the whole thing off in the listener (phrases then fall through to HA as before).
Run the tests: python3 test_echo_timers.py
"""
from __future__ import annotations

import json
import os
import time

import echo_names

DEFAULT_PATH = os.path.expanduser(os.environ.get("ECHO_TIMERS_FILE", "~/.local/share/echo-kitchen/timers.json"))
ALERT_EVERY = 20.0        # seconds between spoken repeats
ALERT_MAX = 300.0         # give up (and mark done) after 5 minutes
ACK_GRACE = 10.0          # a bare "stop"/"okay" this soon after an alert still counts as the acknowledgement
MAX_TIMERS = 10
MAX_SECONDS = 24 * 3600

INTENTS = frozenset({"timer.set", "timer.add", "timer.cancel", "timer.cancel_all", "timer.left", "timer.ack",
                     "spotify.sleep_timer", "spotify.sleep_cancel"})


def fmt_dur(sec) -> str:
    """90 -> '1 minute 30 seconds'; 3600 -> '1 hour'; 4500 -> '1 hour 15 minutes'; 600 -> '10 minutes'."""
    sec = max(0, int(round(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        s = 0
    elif m >= 10:
        s = 0
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m:
        parts.append(f"{m} minute{'s' if m != 1 else ''}")
    if s or not parts:
        parts.append(f"{s} second{'s' if s != 1 else ''}")
    return " ".join(parts)


def _atomic_write(path: str, data: dict):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class TimerManager:
    def __init__(self, path=None, clock=time.time, speak=None, busy=None, pause_music=None,
                 duck_start=None, duck_end=None, log=None):
        self.path = path or DEFAULT_PATH
        self.clock = clock
        self.speak = speak                  # async fn(text)
        self.busy = busy or (lambda: False)
        self.pause_music = pause_music      # fn(): pause Spotify (sleep timer), may block; run via to_thread by the caller if needed
        self.duck_start = duck_start or (lambda: None)
        self.duck_end = duck_end or (lambda: None)
        self.log = log or (lambda m: None)
        self.timers: list[dict] = []        # {id, name, end, total, state: running|ringing, ring_at, next_alert, late}
        self.sleep: dict | None = None      # {end, total}
        self.next_id = 1
        self.ducked = False
        self.ack_until = 0.0
        self.silenced_until = 0.0           # an alert was silenced just now: "cancel the timer" still means that one
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.timers = [t for t in d.get("timers", []) if isinstance(t, dict) and "end" in t and "name" in t]
            self.sleep = d.get("sleep") if isinstance(d.get("sleep"), dict) else None
            self.next_id = max([int(t.get("id", 0)) for t in self.timers] + [int(d.get("next_id", 1)) - 1]) + 1
        except FileNotFoundError:
            return
        except Exception as e:
            self.log(f"timers: unreadable {self.path} ({type(e).__name__}); starting empty")
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass
            self.timers, self.sleep = [], None
            return
        # restart: timers that ended while we were down ring now (once, as "finished N ago"); rings in
        # progress restart their 5-minute window
        now = self.clock()
        for t in self.timers:
            if t.get("state") == "ringing":
                t["state"] = "running"
                t["end"] = min(t["end"], now)
            if t["state"] == "running" and t["end"] <= now - 1:
                t["late"] = True

    def _save(self):
        try:
            _atomic_write(self.path, {"version": 1, "next_id": self.next_id, "saved": self.clock(),
                                      "timers": self.timers, "sleep": self.sleep})
        except Exception as e:
            self.log(f"timers: save failed {type(e).__name__}: {e}")

    # ------------------------------------------------------------ queries
    def ringing(self):
        return [t for t in self.timers if t["state"] == "ringing"]

    def list_running(self):
        return sorted((t for t in self.timers if t["state"] == "running"), key=lambda t: t["end"])

    def remaining(self, t) -> float:
        return max(0.0, t["end"] - self.clock())

    def ctx(self) -> dict:
        return {"timer_alert": bool(self.ringing()) or self.clock() < self.ack_until,
                "sleep_timer": self.sleep is not None}

    def snapshot(self):
        now = self.clock()
        return [{"id": t["id"], "name": t["name"], "end": t["end"], "total": t["total"], "state": t["state"],
                 "left": max(0.0, t["end"] - now)} for t in sorted(self.timers, key=lambda t: t["end"])]

    def find(self, name):
        """The timer named `name` (exact, then as words of a longer name, then close spelling: STT), or None."""
        i = echo_names.find((name or "").lower().strip().removesuffix(" timer"), [t["name"] for t in self.timers], cutoff=0.7)
        return None if i is None else self.timers[i]

    def _unique_name(self, name):
        if not name:
            i = 1
            used = {t["name"].lower() for t in self.timers}
            while f"timer {i}" in used:
                i += 1
            return f"Timer {i}"
        base = name.strip().capitalize() if name.islower() else name.strip()
        used = {t["name"].lower() for t in self.timers}
        if base.lower() not in used:
            return base
        i = 2
        while f"{base} {i}".lower() in used:
            i += 1
        return f"{base} {i}"

    # ------------------------------------------------------------ actions
    def set(self, seconds, name=None) -> dict:
        now = self.clock()
        t = {"id": self.next_id, "name": self._unique_name(name), "end": now + seconds, "total": int(seconds),
             "state": "running", "created": now}
        self.next_id += 1
        self.timers.append(t)
        self._save()
        return t

    def add(self, seconds, name=None):
        t = self.find(name) if name else None
        if t is None:
            return None
        if t["state"] == "ringing":      # "add 2 minutes" to a ringing timer restarts it
            t["state"] = "running"
            t["end"] = self.clock()
            self._maybe_end_alert()
        t["end"] += seconds
        t["total"] += int(seconds)
        t.pop("late", None)
        self._save()
        return t

    def cancel(self, t):
        if t in self.timers:
            self.timers.remove(t)
            self._save()
            self._maybe_end_alert()

    def cancel_all(self) -> int:
        n = len(self.timers)
        self.timers = []
        self._save()
        self._maybe_end_alert()
        return n

    def ack(self, release=True) -> bool:
        """Silence the alert. True if one was ringing. release=False keeps the music paused until release()
        (the listener calls it at the end of the command session, so music does not come back mid-command)."""
        r = self.ringing()
        for t in r:
            self.timers.remove(t)
        self.ack_until = self.clock() + ACK_GRACE
        if r:
            self.silenced_until = self.ack_until
            self._save()
        if release:
            self._maybe_end_alert()
        return bool(r)

    def _stop_alert(self) -> bool:
        """For a cancel without a name: True if it meant the alert that rings, or that a tap or the wake word has just silenced."""
        if not self.ringing() and self.clock() >= self.silenced_until:
            return False
        self.ack(release=False)
        self.silenced_until = 0.0           # asked again: another one is meant
        return True

    def release(self):
        """Resume the music paused for an alert, if the alert is over."""
        self._maybe_end_alert()

    def _maybe_end_alert(self):
        if self.ducked and not self.ringing():
            self.ducked = False
            try:
                self.duck_end()
            except Exception as e:
                self.log(f"timers: duck_end failed {type(e).__name__}: {e}")

    # ------------------------------------------------------------ speech
    def left_text(self, name=None) -> str:
        if name:
            t = self.find(name)
            if t is None:
                return f"I have no {name} timer."
            return f"{self._word(t)}: {fmt_dur(self.remaining(t))} left."
        run = self.list_running()
        if not run:
            return "No timers running."
        if len(run) == 1:
            t = run[0]
            return f"{self._word(t)}: {fmt_dur(self.remaining(t))} left."
        return " ".join(f"{t['name']}, {fmt_dur(self.remaining(t))}." for t in run[:4]) + \
            (f" And {len(run) - 4} more." if len(run) > 4 else "")

    def _pick(self, name):
        """-> (timer, reply). Several timers and no name: no pick, ask."""
        if name:
            t = self.find(name)
            return (t, "") if t else (None, f"I have no {name} timer.")
        run = self.ringing() or self.list_running()      # one that rings is the one people mean
        if len(run) == 1:
            return run[0], ""
        if not run:
            return None, "No timers running."
        return None, "Which timer? " + ", ".join(t["name"] for t in run[:4]) + "."

    def handle(self, intent, args) -> str:
        sec, name = args.get("seconds"), args.get("name")
        if intent == "timer.set":
            if not sec:
                return ("For how long? Say, set a " + (name + " " if name else "") + "timer for ten minutes.")
            if len(self.timers) >= MAX_TIMERS:
                return "That is too many timers. Cancel one first."
            t = self.set(sec, name)
            return f"{self._word(t)} set for {fmt_dur(sec)}."
        if intent == "timer.add":
            if not sec:
                return "Add how long? Say, add two minutes to the timer."
            t, why = self._pick(name)
            if t is None:
                return why
            self.add(sec, t["name"])
            return f"{self._word(t)}: {fmt_dur(self.remaining(t))} left."
        if intent == "timer.cancel":
            if not name and self._stop_alert():
                return "Timer stopped."
            t, why = self._pick(name)
            if t is None:
                return why
            self.cancel(t)
            return f"{self._word(t)} canceled."
        if intent == "timer.cancel_all":
            n = self.cancel_all()
            return "All timers canceled." if n else "No timers running."
        if intent == "timer.left":
            return self.left_text(name)
        if intent == "timer.ack":
            self.ack(release=False)
            return ""
        if intent == "spotify.sleep_timer":
            if not isinstance(sec, int) or sec <= 0:
                return "Say, stop the music in twenty minutes."
            self.sleep = {"end": self.clock() + sec, "total": sec}
            self._save()
            return f"Music will stop in {fmt_dur(sec)}."
        if intent == "spotify.sleep_cancel":
            if self.sleep is None:
                return "No sleep timer is set."
            self.sleep = None
            self._save()
            return "Sleep timer canceled."
        return ""

    @staticmethod
    def _word(t) -> str:
        return t["name"] if t["name"].lower().startswith("timer ") else f"{t['name']} timer"

    def _alert_text(self, rs) -> str:
        now = self.clock()
        if len(rs) == 1:
            t = rs[0]
            late = now - t["end"]
            if t.get("late") and late >= 60 and not t.get("said"):
                return f"The {self._word(t)} finished {fmt_dur(late)} ago."
            return f"{self._word(t)} is done."
        names = [t["name"] for t in rs]
        return " and ".join([", ".join(names[:-1]), names[-1]]) + " timers are done."

    # ------------------------------------------------------------ the clock
    async def tick(self):
        now = self.clock()
        # sleep timer
        if self.sleep and now >= self.sleep["end"]:
            self.sleep = None
            self._save()
            if self.pause_music:
                try:
                    r = self.pause_music()
                    if hasattr(r, "__await__"):
                        await r
                    self.log("timers: sleep timer ended, music paused")
                except Exception as e:
                    self.log(f"timers: sleep pause failed {type(e).__name__}: {e}")
        # running -> ringing
        changed = False
        for t in self.timers:
            if t["state"] == "running" and now >= t["end"]:
                t["state"], t["ring_at"], t["next_alert"] = "ringing", now, now
                changed = True
        rs = self.ringing()
        if changed:
            self._save()
        if not rs:
            return
        # give up after ALERT_MAX
        for t in list(rs):
            if now - t["ring_at"] >= ALERT_MAX:
                self.log(f"timers: an alert was not acknowledged in {int(ALERT_MAX)} s; dropped")
                self.timers.remove(t)
                changed = True
        if changed:
            self._save()
        rs = self.ringing()
        if not rs:
            self._maybe_end_alert()
            return
        due = [t for t in rs if now >= t["next_alert"]]
        if not due or self.busy() or self.speak is None:
            return
        if not self.ducked:
            self.ducked = True
            try:
                self.duck_start()
            except Exception as e:
                self.log(f"timers: duck_start failed {type(e).__name__}: {e}")
        text = self._alert_text(rs)
        for t in rs:
            t["next_alert"] = now + ALERT_EVERY
            t["said"] = True
        try:
            await self.speak(text)
        except Exception as e:
            self.log(f"timers: speak failed {type(e).__name__}: {e}")

    async def run(self, interval=0.5):
        import asyncio
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"timers: tick failed {type(e).__name__}: {e}")
            await asyncio.sleep(interval)
