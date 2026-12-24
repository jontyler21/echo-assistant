#!/usr/bin/env python3
"""Idle art mode for the Echo Show 5.

After ECHO_ART_IDLE_MIN minutes (default 10; 0 = off) with nothing happening, show www/art.html (slow
rotation of public-domain paintings with a clock) in WallPanel, only between ECHO_ART_HOURS (default
07:00-23:00). Anything that happens returns the dashboard FIRST: a wake word, a tap on Talk, a voice
command, a timer or reminder alert, a cooking start, music starting. A touch on the art page itself
navigates home inside the page; the next check sees the page changed and restarts the idle wait.
Kill switch: ECHO_ART=off. Brightness is echo-autodim's job; nothing here touches it.

Pure stdlib, no imports from the listener. Everything outside is injected so the tests need no Echo:

    art = ArtIdle(show=async fn(), home=async fn(), busy=fn() -> str|None, music=fn() -> bool,
                  page=fn() -> 'home'|'art'|'other'|None, log=fn(msg), clock=time.monotonic, wall=datetime.now,
                  idle_min=10, hours=(420, 1380))
    await art.tick()                  # one decision; returns a short reason string (the tests read it)
    await art.run()                   # tick every `period` seconds (the listener's background task)
    art.note_activity(why)            # sync: something happened (restarts the idle wait)
    await art.activity(why)           # something happened; if art is showing, go home first
    await art.command(text)           # 'show art' / 'art mode' / 'stop art' -> (handled, reply)

busy() returns the reason string when something cheap and in-process says "not idle" (a command being
heard or spoken, a timer ringing, cooking open) or None; music() and page() are blocking and run in a thread.
page(): 'home' = only the home dashboard is visible, 'art' = art.html is visible, 'other' = anything else
(Claude dashboard, cooking page, another app in front), None = could not tell.
"""
from __future__ import annotations

import asyncio
import datetime
import os
import re
import time

ART_URL_PATH = "/art.html"


def parse_hours(s: str):
    """'07:00-23:00' -> (420, 1380) minutes after midnight; a bad string gives the default."""
    try:
        a, b = s.split("-")
        f = lambda x: int(x.split(":")[0]) * 60 + int(x.split(":")[1])
        lo, hi = f(a.strip()), f(b.strip())
        if 0 <= lo < 1440 and 0 < hi <= 1440 and lo != hi:
            return lo, hi
    except (ValueError, IndexError, AttributeError):
        pass
    return 420, 1380


def in_hours(wall: datetime.datetime, hours) -> bool:
    m = wall.hour * 60 + wall.minute
    lo, hi = hours
    return lo <= m < hi if lo < hi else (m >= lo or m < hi)


SHOW_RE = re.compile(r"^(?:(?:please )?(?:show|start|open|put on|turn on|switch to|go to) (?:me )?(?:the |some )?"
                     r"(?:art|artwork|paintings?)(?: mode)?|(?:start |turn on |open )?art mode)$")
STOP_RE = re.compile(r"^(?:(?:please )?(?:stop|exit|end|close|hide|turn off|leave|quit) (?:the )?(?:art|artwork|paintings?)(?: mode)?"
                     r"|(?:stop|exit|end|close|turn off|leave|quit) art mode)$")


def _norm(text: str) -> str:
    t = re.sub(r"[^a-z0-9 ]", " ", (text or "").lower())
    t = re.sub(r"^(?:hey |ok |okay )?(?:jarvis |claude )?", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


class ArtIdle:
    def __init__(self, *, show, home, busy, music, page, log=print, clock=time.monotonic,
                 wall=datetime.datetime.now, idle_min=10.0, hours=(420, 1380), enabled=True, period=30.0,
                 blocking=None):
        self.show, self.home, self.busy, self.music, self.page = show, home, busy, music, page
        # how the blocking adb probes run: the listener passes its in_daemon_thread, so a probe stuck on a dead
        # Echo never holds a SIGTERM past systemd's stop timeout (asyncio.run waits for to_thread's executor)
        self.blocking = blocking or asyncio.to_thread
        self.log, self.clock, self.wall = log, clock, wall
        self.idle_s = float(idle_min) * 60.0
        self.hours = hours
        self.enabled = bool(enabled) and self.idle_s > 0
        self.period = period
        self.art_on = False
        self.forced = False          # shown by voice: ignores the quiet hours and music (not alerts or cooking)
        self.last = clock()          # monotonic time of the last thing that happened
        self.lock = asyncio.Lock()   # one navigation at a time (a wake word never races a show)
        self.shown = 0

    # ----------------------------------------------------------------- events
    def note_activity(self, why=""):
        self.last = self.clock()

    async def activity(self, why=""):
        """Something happened. If art is showing, the dashboard comes back before anything else."""
        self.last = self.clock()
        if self.art_on:
            await self._go_home(why)

    async def _go_home(self, why):
        async with self.lock:
            if not self.art_on:
                return
            self.art_on = self.forced = False
            self.last = self.clock()
            self.log(f"art: back to the dashboard ({why})")
            try:
                await self.home()
            except Exception as e:                       # never let a failed page change kill the caller
                self.log(f"art: going home failed {type(e).__name__}: {e}")

    async def _show(self, why, forced=False):
        async with self.lock:
            self.art_on, self.forced = True, forced
            self.last = self.clock()
            self.shown += 1
            self.log(f"art: showing ({why})")
            try:
                await self.show()
            except Exception as e:
                self.art_on = self.forced = False
                self.log(f"art: show failed {type(e).__name__}: {e}")

    # ----------------------------------------------------------------- decision
    async def tick(self) -> str:
        if not self.enabled:
            return "off"
        now = self.clock()
        why = self.busy()
        if self.art_on:
            if why:                                      # a timer rings, cooking opened, a command is being heard
                await self._go_home(why)
                return "home:" + why
            pg = await self.blocking(self.page)
            if pg is None:
                return "art?"                            # cannot tell: leave it
            if pg != "art":                              # a tap on the page, or another app: that is activity
                self.art_on = self.forced = False
                self.last = now
                self.log(f"art: left by itself (page is {pg}); idle wait restarts")
                return "left"
            if not self.forced:
                if not in_hours(self.wall(), self.hours):
                    await self._go_home("quiet hours")
                    return "home:hours"
                if await self.blocking(self.music):
                    await self._go_home("music started")
                    return "home:music"
            return "art"
        if why:
            self.last = now
            return "busy:" + why
        if now - self.last < self.idle_s:
            return "wait"
        if not in_hours(self.wall(), self.hours):
            return "hours"
        if await self.blocking(self.music):
            self.last = now
            return "music"
        pg = await self.blocking(self.page)
        if pg is None:
            return "unknown"                             # adb hiccup: ask again next tick
        if pg == "art":
            # art.html already in front but art_on is False: shown by an earlier listener process (a restart forgets
            # art_on). Adopt it, so wakes, alerts, music and quiet hours send it home again. Before 2026-11-30 this
            # read as 'other' forever: the Echo stayed on art after a restart and wakes left it there.
            self.art_on, self.forced = True, False
            self.log("art: adopted the art page already showing (shown before a listener restart)")
            return "adopt"
        if pg != "home":
            self.last = now                              # Claude dashboard, cooking page, another app: not idle
            return "other"
        # the music and page probes are adb calls (up to seconds): a wake word, tap or alert in that gap must
        # not get the art page pushed over it (2026-11-25 stabilize)
        if self.last > now or self.busy():
            return "busy:raced"
        await self._show("idle %.0f min" % ((now - self.last) / 60.0))
        return "show"

    async def run(self):
        while True:
            try:
                r = await self.tick()
                if r not in ("wait", "off", "art", "hours"):
                    self.log(f"art: {r}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log(f"art: tick error {type(e).__name__}: {e}")
            await asyncio.sleep(self.period)

    # ----------------------------------------------------------------- voice
    def match(self, text):
        """'show' | 'stop' | None. Whole-utterance phrases only: 'art' inside a sentence is not a command."""
        t = _norm(text)
        if SHOW_RE.match(t):
            return "show"
        if STOP_RE.match(t):
            return "stop"
        return None

    async def command(self, text):
        """-> (handled, reply). Never speaks for show (the screen changes); 'stop' is already home after the wake."""
        m = self.match(text)
        if m is None:
            return False, ""
        if m == "stop":
            self.last = self.clock()
            if self.art_on:
                await self._go_home("voice: stop art")
            return True, ""
        if not self.enabled:
            return True, "Art mode is off."
        await self._show("voice", forced=True)
        return True, ""

    def status(self):
        return {"enabled": self.enabled, "art_on": self.art_on, "forced": self.forced, "idle_min": self.idle_s / 60.0,
                "hours": self.hours, "shown": self.shown}


def config_from_env(env=None):
    e = os.environ if env is None else env
    off = e.get("ECHO_ART", "on").lower() in ("0", "off", "false", "no")
    try:
        mins = float(e.get("ECHO_ART_IDLE_MIN", "10"))
    except ValueError:
        mins = 10.0
    return {"enabled": not off and mins > 0, "idle_min": max(0.0, mins), "hours": parse_hours(e.get("ECHO_ART_HOURS", "07:00-23:00"))}
