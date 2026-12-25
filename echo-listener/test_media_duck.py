"""Tests for media_duck.py. Run: python3 -I test_media_duck.py  (or with --live for read-only Echo checks)

testdata/media_session_real_idle.txt is a real `dumpsys media_session` from the Echo (Spotify
installed, logged out: state=7). Playing/paused samples are made from it by changing only the
PlaybackState values, because nothing may be played on the Echo during testing.
"""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import media_duck as md  # noqa: E402

REAL = open(os.path.join(HERE, "testdata", "media_session_real_idle.txt"), encoding="utf-8").read()
SPOT_OLD = ("state=PlaybackState {state=7, position=-1, buffered position=0, speed=0.0, "
            "updated=56340111, actions=141312, custom actions=[], active item id=-1, "
            "error=Please login to use Spotify. [110]}")
assert SPOT_OLD in REAL


def spotify(state, pos, item=42):
    return REAL.replace(SPOT_OLD, f"state=PlaybackState {{state={state}, position={pos}, buffered "
                        f"position=0, speed=1.0, updated=1, actions=1, custom actions=[], "
                        f"active item id={item}, error=null}}")


PLAYING = spotify(3, 61000)
PAUSED = spotify(2, 95000)
FRONT_SPOT = "    mResumedActivity: ActivityRecord{c28f356 u0 com.spotify.music/.MainActivity t57}\n"
FRONT_WP = "    mResumedActivity: ActivityRecord{e799f6 u0 xyz.wallpanel.app/.ui.activities.BrowserActivityNative t51}\n"
M = md.MARK


class FakeEcho:
    """Answers the module's shell scripts like the Echo would."""

    def __init__(self, sessions, front):
        self.sessions, self.front, self.cmds = sessions, front, []
        self.after_pause = PAUSED

    def __call__(self, script, timeout):
        self.cmds.append(script)
        if script == md.WAKE_SH:
            out = f"{self.sessions}\n{M}\n{self.front}{M}\n"
            if "state=PlaybackState {state=3," in self.sessions:
                self.sessions = self.after_pause
                out += f"PAUSED\n{M}\n{self.sessions}"
            return out
        if script == md.STATE_SH:
            return f"{self.sessions}\n{M}\n{self.front}{M}\n"
        if script.startswith("am start -n xyz.wallpanel"):
            self.front = FRONT_WP
        if script.startswith("monkey -p com.spotify.music"):
            self.front = FRONT_SPOT
        if script == md.CMD_PLAY:
            self.sessions = PLAYING
        return ""

    def sent(self, prefix):
        return [c for c in self.cmds if c.startswith(prefix)]


def duck(echo, **kw):
    kw.setdefault("switch", True)
    return md.MediaDuck(enabled=True, runner=echo, log=lambda *_: None, **kw)


class Parse(unittest.TestCase):
    def test_real_dump(self):
        s = md.parse_sessions(REAL)
        self.assertEqual([x["package"] for x in s], ["com.spotify.music", "com.android.bluetooth"])
        self.assertEqual(s[0]["state"], 7)
        self.assertTrue(s[0]["active"])
        self.assertFalse(s[1]["active"])
        self.assertIsNone(md.playing_session(s))

    def test_playing_paused(self):
        p = md.parse_sessions(PLAYING)[0]
        self.assertEqual((p["state"], p["position"], p["item"]), (3, 61000, 42))
        self.assertEqual(md.playing_session(md.parse_sessions(PLAYING))["package"], "com.spotify.music")
        self.assertIsNone(md.playing_session(md.parse_sessions(PAUSED)))

    def test_resumed(self):
        self.assertEqual(md.parse_resumed(FRONT_SPOT), "com.spotify.music/.MainActivity")
        self.assertIsNone(md.parse_resumed(""))

    def test_empty(self):
        self.assertEqual(md.parse_sessions(""), [])


class FakeSpotify:
    """The Web API: pause is refused while nothing plays."""
    class SpotifyError(Exception):
        pass

    def __init__(self):
        self.playing, self.calls = True, []

    def _player(self, method, path):
        self.calls.append(path.rsplit("/", 1)[1])
        if path.endswith("pause") and not self.playing:
            raise self.SpotifyError("Spotify refused that.")
        self.playing = path.endswith("play")


class Interrupted(unittest.TestCase):
    """The wake word or a tap cuts a reply: a second command starts while the music is still held for the first."""

    def turn(self, d, first, second):
        def wake():
            d.on_wake().join(5)
            d._api_thread.join(5)
        wake()
        d.on_hold(first)
        wake()
        d.on_done(second).join(5)

    def make(self):
        e = FakeEcho(PAUSED, FRONT_WP)        # adb never sees it play: the Web API was faster
        d, sp = duck(e), FakeSpotify()
        d.api, d._spotify = True, lambda: sp
        return d, sp

    def test_the_music_comes_back_after_the_second_command(self):
        d, sp = self.make()
        self.turn(d, "what is the weather", "what time is it")
        self.assertEqual((sp.playing, sp.calls), (True, ["pause", "pause", "play"]))
        self.assertIsNone(d.api_paused)

    def test_a_stop_in_the_first_command_still_counts(self):
        d, sp = self.make()
        self.turn(d, "pause the music", "what time is it")
        self.assertFalse(sp.playing)
        sp.playing = True                     # and only for that turn
        d.on_wake().join(5)
        d._api_thread.join(5)
        d.on_done("what time is it").join(5)
        self.assertTrue(sp.playing)


class Flow(unittest.TestCase):
    def test_pause_switch_resume_return(self):
        e = FakeEcho(PLAYING, FRONT_SPOT)
        d = duck(e)
        d.wake_sync()
        self.assertEqual(len([c for c in e.cmds if c == md.WAKE_SH]), 1)
        self.assertTrue(d.media_playing())
        self.assertEqual(d.paused["position"], 95000)          # position read after the pause
        self.assertEqual(len(e.sent("am start -n xyz.wallpanel")), 1)
        d.done_sync("what's the weather")
        self.assertEqual(e.sent(md.CMD_PLAY), [md.CMD_PLAY])
        self.assertEqual(len(e.sent("monkey -p com.spotify.music")), 1)
        self.assertIsNone(d.paused)

    def test_nothing_playing_does_nothing(self):
        e = FakeEcho(REAL, FRONT_WP)
        d = duck(e)
        d.wake_sync()
        d.done_sync("hi")
        self.assertEqual(e.cmds, [md.WAKE_SH])                 # one read, no keys, no switching

    def test_user_said_pause(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(e)
        d.wake_sync()
        d.done_sync("pause the music")
        self.assertEqual(e.sent(md.CMD_PLAY), [])

    def test_user_changed_track(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(e)
        d.wake_sync()
        e.sessions = spotify(2, 1000, item=43)
        d.done_sync("ok")
        self.assertEqual(e.sent(md.CMD_PLAY), [])

    def test_user_seeked(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(e)
        d.wake_sync()
        e.sessions = spotify(2, 150000)
        d.done_sync("ok")
        self.assertEqual(e.sent(md.CMD_PLAY), [])

    def test_already_playing_again(self):            # user (or HA "play X") started playback
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(e)
        d.wake_sync()
        e.sessions = PLAYING
        d.done_sync("play some jazz")
        self.assertEqual(e.sent(md.CMD_PLAY), [])

    def test_too_old(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(e, max_hold=10)
        d.wake_sync()
        d.paused["t"] -= 11
        d.done_sync("ok")
        self.assertEqual(e.sent(md.CMD_PLAY), [])

    def test_navigation_stays_on_wallpanel(self):
        e = FakeEcho(PLAYING, FRONT_SPOT)
        d = duck(e)
        d.wake_sync()
        d.done_sync("go home")
        self.assertEqual(e.sent("monkey"), [])
        self.assertEqual(len(e.sent(md.CMD_PLAY)), 1)   # music still resumes

    def test_user_opened_other_app(self):
        e = FakeEcho(PLAYING, FRONT_SPOT)
        d = duck(e)
        d.wake_sync()
        e.front = "    mResumedActivity: ActivityRecord{1 u0 org.fdroid.fdroid/.Main t9}\n"
        d.done_sync("ok")
        self.assertEqual(e.sent("monkey"), [])

    def test_switch_off(self):
        e = FakeEcho(PLAYING, FRONT_SPOT)
        d = duck(e, switch=False)
        d.wake_sync()
        d.done_sync("ok")
        self.assertEqual(e.sent("am start"), [])
        self.assertEqual(len(e.sent(md.CMD_PLAY)), 1)

    def test_disabled(self):
        e = FakeEcho(PLAYING, FRONT_SPOT)
        d = md.MediaDuck(enabled=False, runner=e, log=lambda *_: None)
        self.assertIsNone(d.on_wake())
        self.assertIsNone(d.on_done("x"))
        self.assertEqual(e.cmds, [])

    def test_adb_failure_is_harmless(self):
        def boom(script, timeout):
            raise TimeoutError("adb hung")
        d = duck(boom)
        d.wake_sync()
        d.done_sync("ok")
        self.assertIsNone(d.paused)

    def test_threads_order_and_nonblocking(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        slow = lambda s, t: (time.sleep(0.3), e(s, t))[1]
        d = duck(slow)
        t0 = time.monotonic()
        d.on_wake()
        d.on_done("ok").join(3)         # done must wait for the wake thread's pause
        self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(len(e.sent(md.CMD_PLAY)), 1)

    def test_on_wake_returns_fast(self):
        e = FakeEcho(PLAYING, FRONT_WP)
        d = duck(lambda s, t: (time.sleep(0.5), e(s, t))[1])
        t0 = time.monotonic()
        th = d.on_wake()
        self.assertLess(time.monotonic() - t0, 0.05)
        th.join(2)


class Strict(unittest.TestCase):
    def test_wake_addr(self):
        d = duck(FakeEcho(REAL, FRONT_WP))
        self.assertEqual(d.wake_addr("n", "s"), "n")
        d._playing = True
        self.assertEqual(d.wake_addr("n", "s"), "s")
        self.assertEqual(d.wake_addr("n"), "n")

    def test_poller(self):
        d = duck(lambda s, t: "1\n")
        d.start_poller(interval=0.05)
        time.sleep(0.2)
        self.assertTrue(d.media_playing())


class Live(unittest.TestCase):
    """Read-only checks against the real Echo (no keys are sent: nothing is playing)."""

    @unittest.skipUnless("--live" in sys.argv, "needs --live")
    def test_live_read_only(self):
        d = md.MediaDuck(enabled=True, switch=False, log=print)
        out = d._run(md.STATE_SH)
        parts = out.split(md.MARK)
        sessions = md.parse_sessions(parts[0])
        print("live sessions:", sessions, "front:", md.parse_resumed(parts[1]))
        self.assertTrue(sessions, "no media sessions parsed from the real device")
        if md.playing_session(sessions):
            self.skipTest("something is playing; skipping wake test so nothing is paused")
        sent = []
        real = d.runner
        d.runner = lambda s, t: (sent.append(s), real(s, t))[1]
        t0 = time.monotonic()
        d.wake_sync()
        print(f"wake round trip {time.monotonic() - t0:.2f}s")
        d.done_sync("test")
        self.assertEqual(sent, [md.WAKE_SH])
        self.assertIsNone(d.paused)


if __name__ == "__main__":
    argv = [a for a in sys.argv if a != "--live"]
    unittest.main(argv=argv, verbosity=1)
