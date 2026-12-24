"""'open Spotify' must return at once even when Spotify takes ~20 s to start (no Echo, no audio).
Run: python3 -E -s test_open_bg.py"""
import asyncio
import os
import sys
import time
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402


class T(unittest.TestCase):
    def test_returns_at_once_then_runs_resume_and_video(self):
        async def go():
            li = L.Listener.__new__(L.Listener)
            calls = []

            async def music(text, cmd):
                await asyncio.sleep(0.3)          # a slow cold start
                calls.append(("music", cmd))

            async def show_video(text, quiet=False):
                calls.append(("video", quiet))

            li.music, li.show_video = music, show_video
            t0 = time.monotonic()
            li.open_spotify_bg("open spotify")
            self.assertLess(time.monotonic() - t0, 0.05)
            self.assertEqual(calls, [])
            await li._open_task
            return calls

        calls = asyncio.run(go())
        self.assertEqual(calls[0], ("music", "resume"))
        if L.OPEN_SPOTIFY_VIDEO:
            self.assertEqual(calls[1], ("video", True))

    def test_new_open_replaces_old(self):
        async def go():
            li = L.Listener.__new__(L.Listener)
            n = []

            async def music(text, cmd):
                await asyncio.sleep(0.2)
                n.append(text)

            async def show_video(text, quiet=False):
                pass

            li.music, li.show_video = music, show_video
            li.open_spotify_bg("first")
            first = li._open_task
            li.open_spotify_bg("second")
            await li._open_task
            await asyncio.sleep(0)
            return n, first.cancelled()

        n, cancelled = asyncio.run(go())
        self.assertEqual(n, ["second"])
        self.assertTrue(cancelled)

    def _bg_state(self, new_wake=False, capturing=False):
        """music() sets "thinking" after the command loop went idle."""
        class VS:
            state = "idle"

            def set(self, s, **kw):
                self.state = s

        async def go():
            li = L.Listener.__new__(L.Listener)
            li.vs, li.detections, li.in_capture = VS(), 1, False

            async def music(text, cmd):
                li.vs.set("thinking", hint="Playing X.")
                if new_wake:
                    li.detections += 1
                li.in_capture = capturing

            async def show_video(text, quiet=False):
                li.vs.set("thinking", hint="Opening the video")

            li.music, li.show_video = music, show_video
            li.open_spotify_bg("open spotify")
            await li._open_task
            return li.vs.state

        return asyncio.run(go())

    def test_background_open_returns_state_to_idle(self):
        self.assertEqual(self._bg_state(), "idle")

    def test_background_open_leaves_newer_wake_alone(self):
        self.assertEqual(self._bg_state(new_wake=True), "thinking")
        self.assertEqual(self._bg_state(capturing=True), "thinking")


if __name__ == "__main__":
    unittest.main()
