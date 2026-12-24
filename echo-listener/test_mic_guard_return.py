#!/usr/bin/env python3
"""Mic guard: an idle Spotify screen goes back to the dashboard. No Echo, no adb. Run: python3 test_mic_guard_return.py"""
import asyncio
import unittest

import echo_listener as L


class Idle(unittest.TestCase):
    def check(self, focus, session):
        saved = L._adb_run, L.spotify_echo.session

        def sess():
            if isinstance(session, Exception):
                raise session
            return session
        L._adb_run, L.spotify_echo.session = (lambda a, timeout=6: focus), sess
        try:
            return L.spotify_idle_in_front()
        finally:
            L._adb_run, L.spotify_echo.session = saved

    def test_only_idle_spotify_counts(self):
        sp = "mCurrentFocus=Window{1 u0 com.spotify.music/com.spotify.music.MainActivity}"
        self.assertTrue(self.check(sp, {"state": 2}))
        self.assertTrue(self.check(sp, None))
        for st in (3, 6, 8):
            self.assertFalse(self.check(sp, {"state": st}), st)
        self.assertFalse(self.check("mCurrentFocus=Window{1 u0 com.other/x}", {"state": 2}))
        self.assertFalse(self.check(None, {"state": 2}))
        self.assertFalse(self.check(sp, L.spotify_echo.SpotifyError("gone")))


class Guard(unittest.TestCase):
    def run_guard(self, idle, return_s=30, give_up=200):
        """Fake clock; the dashboard is in front only after ensure_wallpanel_front. Returns (seconds, raised)."""
        t, raised = [1000.0], []
        names = ("wallpanel_front_fast", "spotify_idle_in_front", "ensure_wallpanel_front", "log", "time", "asyncio",
                 "SPOTIFY_RETURN_S", "MIC_GUARD", "spotify_echo")
        saved = {n: getattr(L, n) for n in names}

        class Clock:
            monotonic = staticmethod(lambda: t[0])

        class Aio:
            @staticmethod
            async def to_thread(f, *a):
                return f(*a)

            @staticmethod
            async def sleep(s):
                t[0] += s
        real, self.shell = saved["spotify_echo"], []
        L.spotify_echo = type("S", (), {"LOCK_SH": real.LOCK_SH, "SpotifyError": real.SpotifyError,
                                        "_sh": staticmethod(self.shell.append)})
        L.wallpanel_front_fast = lambda trust: bool(raised) or t[0] - 1000 >= give_up
        L.spotify_idle_in_front = lambda: idle(t[0] - 1000)
        L.ensure_wallpanel_front = lambda: raised.append(t[0] - 1000)
        L.log, L.time, L.asyncio, L.SPOTIFY_RETURN_S, L.MIC_GUARD = (lambda m: None), Clock, Aio, return_s, True
        try:
            mic = L.AdbMic.__new__(L.AdbMic)
            asyncio.run(mic.wait_until_safe())
        finally:
            for n, v in saved.items():
                setattr(L, n, v)
        return raised

    def test_returns_after_30_idle_seconds(self):
        raised = self.run_guard(lambda s: True)
        self.assertEqual(len(raised), 1)
        self.assertEqual(self.shell, [L.spotify_echo.LOCK_SH])
        self.assertTrue(30 <= raised[0] <= 42, raised)

    def test_playing_resets_the_count(self):
        raised = self.run_guard(lambda s: not 18 <= s < 27)
        self.assertTrue(raised and raised[0] >= 57, raised)

    def test_never_while_not_idle_or_switched_off(self):
        self.assertEqual(self.run_guard(lambda s: False), [])
        self.assertEqual(self.run_guard(lambda s: True, return_s=0), [])


if __name__ == "__main__":
    unittest.main()
