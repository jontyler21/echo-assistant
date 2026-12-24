"""Offline tests for the listener's 'show the video' / 'back to the dashboard' wiring (no Echo, no audio).
Run: python3 -E -s test_listener_video.py"""
import asyncio
import os
import sys
import unittest

os.environ["ECHO_MEM"] = "0"          # echo_memory must never reach the real Echo from a test
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import spotify_echo as se  # noqa: E402


class VS:
    def __init__(self):
        self.calls = []

    def set(self, state, **kw):
        self.calls.append((state, kw))


class Mic:
    def __init__(self):
        self.paused = []

    def guard_pause(self, why):
        self.paused.append(why)


class Duck:
    _wake_thread = None


def make():
    li = L.Listener.__new__(L.Listener)
    li.vs, li.mic, li.said, li.pages, li.lat = VS(), Mic(), [], [], {}

    async def say(text):
        li.said.append(text)

    async def go_page(url, name):
        li.pages.append(name)
    li.say, li.go_page = say, go_page
    return li


class T(unittest.TestCase):
    def setUp(self):
        self.saved = (se.show_video, se.return_to_dashboard, L.media_duck.default, L.VOICE_CMDS, L.ECHO_MUSIC)
        L.media_duck.default = lambda: Duck()
        self.mem = L.echo_memory.default
        L.echo_memory.default = lambda: type("M", (), {"on_home": lambda s: None, "before_heavy_app": lambda s: None})()
        L.subprocess.run = self._no_adb
        se._sh = lambda *a, **k: self.fail("adb from a test")
        L.VOICE_CMDS, L.ECHO_MUSIC = True, False      # no Spotify follow-up lookups

    def _no_adb(self, *a, **k):
        raise AssertionError(f"subprocess from a test: {a[:1]}")

    def tearDown(self):
        se.show_video, se.return_to_dashboard, L.media_duck.default, L.VOICE_CMDS, L.ECHO_MUSIC = self.saved
        L.echo_memory.default = self.mem

    def test_show_video_routes_and_pauses_mic_silently(self):
        def fake(before_raise=None):
            before_raise()
            return True, "Showing the video."
        se.show_video = fake
        li = make()

        async def go():
            await li.handle("show the video")
            await asyncio.sleep(0)                       # call_soon_threadsafe runs the mic pause
        asyncio.run(go())
        self.assertEqual(li.lat["route"], "voice:spotify.show_video")
        self.assertEqual(li.mic.paused, ["showing the Spotify video"])
        self.assertEqual(li.said, [])

    def test_audio_only_is_spoken(self):
        se.show_video = lambda before_raise=None: (False, "This one is audio only.")
        li = make()
        asyncio.run(li.handle("watch this"))
        self.assertEqual(li.said, ["This one is audio only."])
        self.assertEqual(li.mic.paused, [])

    def test_error_is_spoken(self):
        def boom(before_raise=None):
            raise se.SpotifyError("Spotify did not open the video.")
        se.show_video = boom
        li = make()
        asyncio.run(li.handle("play the video"))
        self.assertEqual(li.said, ["Spotify did not open the video."])

    def test_back_to_dashboard(self):
        calls = []
        se.return_to_dashboard = lambda reason="voice": calls.append(reason) or "Back to the dashboard."
        li = make()
        asyncio.run(li.handle("back to the dashboard"))
        self.assertEqual(calls, ["voice"])
        self.assertEqual(li.pages, ["home"])

    def test_go_home_still_old_route(self):
        se.return_to_dashboard = lambda reason="voice": self.fail("not for go home")
        li = make()
        asyncio.run(li.handle("go home"))
        self.assertEqual(li.lat["route"], "home")


if __name__ == "__main__":
    unittest.main(verbosity=1)
