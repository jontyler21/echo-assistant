"""Offline tests for spotify_echo.py (adb is mocked). Run: python3 -I test_spotify_echo.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spotify_echo as se

SESSION = """  Media button session is com.spotify.music/spotify-media-session (userId=0)
  Sessions Stack - have 2 sessions:
    spotify-media-session com.spotify.music/spotify-media-session (userId=0)
      ownerPid=2369, ownerUid=10154, userId=0
      active=true
      state=PlaybackState {{state={state}, position=3443, buffered position=0, speed=0.0, updated=1, actions=3025844, custom actions=[], active item id={item}, error=null}}
      metadata: size=18, description={desc}
    BluetoothMediaBrowserService com.android.bluetooth/BluetoothMediaBrowserService (userId=0)
      state=PlaybackState {{state=0, position=0, active item id=-1, error=null}}
      metadata: size=0, description=null, null, null
"""


class FakeEcho:
    def __init__(self, running=True, state=2, item=21, desc="The Wave, Jungle, The Wave", front="wallpanel"):
        self.running, self.state, self.item, self.desc, self.front = running, state, item, desc, front
        self.cmds = []

    def sh(self, script, timeout=8.0):
        self.cmds.append(script)
        if script == "dumpsys media_session":
            if not self.running:
                return "  Sessions Stack - have 0 sessions:\n"
            return SESSION.format(state=self.state, item=self.item, desc=self.desc)
        if "mResumedActivity" in script:
            act = ("xyz.wallpanel.app/.ui.activities.BrowserActivityNative" if self.front == "wallpanel"
                   else "com.spotify.music/.MainActivity")
            return f"    mResumedActivity: ActivityRecord{{1 u0 {act} t89}}\n"
        if script.startswith("am start -n com.spotify.music"):
            self.running, self.front = True, "spotify"
        elif script.startswith("am start -n xyz.wallpanel"):
            self.front = "wallpanel"
        elif script == "input keyevent 126":
            self.state = 3
        elif script == "input keyevent 127":
            self.state = 2
        elif "MEDIA_PLAY_FROM_SEARCH" in script:
            self.front, self.state, self.item, self.desc = "spotify", 3, 99, "So What, Miles Davis, Kind of Blue"
        return ""


class T(unittest.TestCase):
    def setUp(self):
        self.e = FakeEcho()
        se._sh = self.e.sh
        se._sleep = lambda s: None
        se._api = lambda: None

    def test_session_parse(self):
        s = se.session()
        self.assertEqual((s["state"], s["item"]), (2, 21))
        self.assertEqual(se._label(s["title"]), "The Wave by Jungle")

    def test_label_comma_title(self):
        self.assertEqual(se._label("Someday, Somewhere, Jungle, Sunshine"), "Someday, Somewhere by Jungle")

    def test_resume_keeps_wallpanel(self):
        self.assertEqual(se.resume(), "Playing The Wave by Jungle.")
        self.assertEqual(self.e.front, "wallpanel")
        self.assertFalse(any(c.startswith("am start -n com.spotify") for c in self.e.cmds))

    def test_resume_starts_app_when_killed_then_returns_front(self):
        self.e.running = False
        se.resume()
        self.assertEqual(self.e.front, "wallpanel")
        self.assertEqual(self.e.state, 3)

    def test_play_query_shows_search_then_front_when_playing(self):
        se.SEARCH_WATCH_S = 5
        reply = se.play("some miles davis on spotify")
        self.assertIn("search for some miles davis", reply)
        intent = [c for c in self.e.cmds if "MEDIA_PLAY_FROM_SEARCH" in c][0]
        self.assertIn("-f 0x30000000 --es query 'some miles davis'", intent)
        se._start_watch_last = None
        import threading
        for t in threading.enumerate():
            if t.name == "spotify-search-watch":
                t.join(5)
        self.assertEqual(self.e.front, "wallpanel")   # the fake started playing; watcher raised WallPanel

    def test_quotes_stripped(self):
        se.play("don't stop me now; rm -rf")
        intent = [c for c in self.e.cmds if "MEDIA_PLAY_FROM_SEARCH" in c][0]
        self.assertIn("'dont stop me now rm -rf'", intent)

    def test_api_used_when_configured(self):
        class FakeAPI:
            class SpotifyError(Exception):
                pass
            calls = []
            @classmethod
            def play(cls, q):
                cls.calls.append(q)
                return "Playing Kind of Blue."
        se._api = lambda: FakeAPI
        self.assertEqual(se.play("kind of blue"), "Playing Kind of Blue.")
        self.assertFalse(any("MEDIA_PLAY_FROM_SEARCH" in c for c in self.e.cmds))

    def test_api_gets_raw_transcript(self):
        class FakeAPI:
            class SpotifyError(Exception):
                pass
            class Unsupported(SpotifyError):
                pass
            calls = []
            @classmethod
            def play(cls, q, raw=None):
                cls.calls.append((q, raw))
                return "Playing blink-182."
        se._api = lambda: FakeAPI
        self.assertEqual(se.play("blink", raw="Play Blink-182."), "Playing blink-182.")
        self.assertEqual(FakeAPI.calls, [("blink", "Play Blink-182.")])

    def test_unsupported_falls_back_to_search_screen(self):
        class FakeAPI:
            class SpotifyError(Exception):
                pass
            class Unsupported(SpotifyError):
                pass
            @classmethod
            def play(cls, q, raw=None):
                raise cls.Unsupported("Spotify doesn't let me open Discover Weekly directly.")
        se._api = lambda: FakeAPI
        se.SEARCH_WATCH_S = 0.1
        reply = se.play("my discover weekly")
        self.assertTrue(reply.startswith("Spotify doesn't let me open Discover Weekly directly. Here is"))
        self.assertTrue(any("MEDIA_PLAY_FROM_SEARCH" in c and "'my discover weekly'" in c for c in self.e.cmds))

    def connect(self, online_after, error="The Echo's Spotify player is not online."):
        """A Web API that knows the Echo's player only after `online_after` seconds of waiting. The clock moves only by waiting."""
        self.t, self.logs, tries = 0.0, [], []

        class FakeAPI:
            class SpotifyError(Exception):
                pass

            @staticmethod
            def play(q, raw=None):
                tries.append(q)
                if self.t < online_after:
                    raise FakeAPI.SpotifyError(error)
                return "Playing Kind of Blue."

        def sleep(s):
            self.t += s
        old = se._sleep, se._clock, se.log
        se._api, se._sleep, se._clock, se.log = lambda: FakeAPI, sleep, lambda: self.t, self.logs.append
        self.addCleanup(lambda: (setattr(se, "_sleep", old[0]), setattr(se, "_clock", old[1]), setattr(se, "log", old[2])))
        return tries

    def searched(self):
        return any("MEDIA_PLAY_FROM_SEARCH" in c for c in self.e.cmds)

    def test_waits_for_the_player_to_come_online(self):
        self.connect(2.0)
        self.assertEqual(se.play("kind of blue"), "Playing Kind of Blue.")
        self.assertFalse(self.searched())
        self.assertEqual(self.e.front, "wallpanel")        # the microphone stays on
        self.assertIn("online after 2.0 s", self.logs[-1])

    def test_player_online_at_once_is_not_logged(self):
        self.connect(0)
        self.assertEqual(se.play("kind of blue"), "Playing Kind of Blue.")
        self.assertEqual((self.t, self.logs), (0.0, []))

    def test_idle_spotify_is_opened_once_to_come_online(self):
        """The app can run for days and still be gone from Spotify's list of players: opening it registers it again."""
        self.connect(2.0)
        se.play("kind of blue")
        self.assertEqual(sum(c.startswith("am start -n com.spotify.music") for c in self.e.cmds), 1)

    def test_spotify_just_started_is_not_opened_twice(self):
        self.e.running = False
        self.connect(2.0)
        se.play("kind of blue")
        self.assertEqual(sum(c.startswith("am start -n com.spotify.music") for c in self.e.cmds), 1)

    def test_dashboard_is_raised_again_when_spotify_came_up_late(self):
        """Spotify's window can appear after the dashboard was raised; left in front, it would keep the microphone off while music plays."""
        self.connect(2.0)
        real, raised = self.e.sh, []

        def sh(script, timeout=8.0):
            out = real(script, timeout)
            if script.startswith("am start -n xyz.wallpanel"):
                raised.append(1)
                if len(raised) == 1:
                    self.e.front = "spotify"
            return out
        se._sh = sh
        self.assertEqual(se.play("kind of blue"), "Playing Kind of Blue.")
        self.assertEqual(self.e.front, "wallpanel")

    def test_an_unreadable_window_list_does_not_hide_that_music_plays(self):
        self.connect(2.0)
        real = self.e.sh

        def sh(script, timeout=8.0):
            if "mResumedActivity" in script:
                raise se.SpotifyError("The Echo is not reachable.")
            return real(script, timeout)
        se._sh = sh
        self.assertEqual(se.play("kind of blue"), "Playing Kind of Blue.")

    def test_player_that_stays_offline_falls_back_to_search(self):
        self.connect(1e9)
        se.SEARCH_WATCH_S = 0.1
        self.assertTrue(se.play("kind of blue").startswith("Here is Spotify's search"))
        self.assertTrue(self.searched())
        self.assertIn("not online", self.logs[0])
        self.assertNotIn("kind of blue", " ".join(self.logs))      # numbers and reasons only, never what was asked

    def test_a_title_that_sounds_like_the_error_is_not_mistaken_for_it(self):
        """The words asked for are in this answer: waiting would be useless, and the log must not get them."""
        tries = self.connect(1e9, "I couldn't find we are not online on Spotify.")
        with self.assertRaisesRegex(se.SpotifyError, "couldn't find"):
            se.play("we are not online")
        self.assertEqual((len(tries), self.logs), (1, []))

    def test_the_two_sentences_are_the_ones_spotify_host_says(self):
        import spotify_host as sh
        with open(sh.__file__, encoding="utf-8") as f:
            src = f.read()
        for sentence in se.OFFLINE:
            self.assertIn(f'SpotifyError("{sentence}")', src)

    def test_other_errors_are_not_repeated(self):
        tries = self.connect(1e9, "Spotify is rate limiting us. Try again in a minute.")
        with self.assertRaisesRegex(se.SpotifyError, "rate limiting"):
            se.play("kind of blue")
        self.assertEqual(len(tries), 1)

    def test_followup_idle_is_cheap(self):
        import spotify_host as sh
        sh._fstate.update(last=None, pending=None)
        self.assertIsNone(se.followup("no, the other one"))
        self.assertEqual(self.e.cmds, [])          # no adb either
        self.assertIsNone(se.pending())

    def test_followup_delegates(self):
        import spotify_host as sh, time
        sh._fstate.update(last=None, pending={"d": {"options": [], "alts": []}, "t": time.time()})
        try:
            self.assertEqual(se.followup("never mind"), "Okay.")
        finally:
            sh._fstate.update(last=None, pending=None)

    def test_now_and_pause(self):
        self.assertEqual(se.now_playing(), "Paused on The Wave by Jungle.")
        se.resume()
        self.assertTrue(se.playing())
        se.pause()
        self.assertFalse(se.playing())


class ApiControls(unittest.TestCase):
    """The Web API fast path for play/pause/next/previous (no network: a fake spotify_host)."""

    def setUp(self):
        self.e = FakeEcho()
        se._sh = self.e.sh
        se._sleep = lambda s: None
        calls = self.calls = []
        state = self.state = {"device": {"id": "echo1", "name": se.ECHO_DEVICE_NAME}, "is_playing": False,
                              "item": {"name": "The Wave", "artists": [{"name": "Jungle"}]}}

        class FakeAPI:
            class SpotifyError(Exception):
                pass

            @staticmethod
            def _api(method, path, params=None, body=None):
                calls.append((method, path, (params or {}).get("device_id")))
                if method == "GET":
                    return state
                return None
        se._api = lambda: FakeAPI

    def test_resume_via_api_no_adb(self):
        self.assertEqual(se.resume(), "Playing The Wave by Jungle.")
        self.assertIn(("PUT", "/me/player/play", "echo1"), self.calls)
        self.assertEqual(self.e.cmds, [])

    def test_pause_when_already_paused_sends_nothing(self):
        self.assertEqual(se.pause(), "Paused.")
        self.assertEqual([c for c in self.calls if c[0] != "GET"], [])
        self.assertEqual(self.e.cmds, [])

    def test_next_via_api(self):
        self.assertEqual(se.next_track(), "Next song.")
        self.assertIn(("POST", "/me/player/next", "echo1"), self.calls)

    def test_other_device_active_falls_back_to_keys(self):
        self.state["device"] = {"id": "phone", "name": "Pixel"}
        se.pause()
        self.assertEqual([c for c in self.calls if c[0] != "GET"], [])   # the phone is never touched
        self.assertIn("input keyevent 127", self.e.cmds)

    def test_api_error_falls_back(self):
        def boom(*a, **k):
            raise RuntimeError("network")
        se._api().__class__  # noqa
        api = se._api()
        api._api = staticmethod(boom)
        se.next_track()
        self.assertIn("input keyevent 87", self.e.cmds)

    def test_switch_off(self):
        se.API_CONTROLS = False
        try:
            se.next_track()
        finally:
            se.API_CONTROLS = True
        self.assertEqual(self.calls, [])
        self.assertIn("input keyevent 87", self.e.cmds)


if __name__ == "__main__":
    unittest.main()
