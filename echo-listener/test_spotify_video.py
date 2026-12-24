"""Offline tests for the Spotify video player, the return to the dashboard and the rotation guard in
spotify_echo.py (adb and the Web API are stubbed). Run: python3 -I test_spotify_video.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spotify_echo as se

SESSION = """  Media button session is com.spotify.music/spotify-media-session (userId=0)
  Sessions Stack - have 1 sessions:
    spotify-media-session com.spotify.music/spotify-media-session (userId=0)
      active=true
      state=PlaybackState {{state={state}, position=3443, buffered position=0, speed=1.0, updated=1, actions=3025844, custom actions=[], active item id=7, error=null}}
      metadata: size=18, description={desc}
"""
NP = "com.spotify.music/com.spotify.nowplaying.musicinstallation.NowPlayingActivity"
MAIN = "com.spotify.music/.MainActivity"
WP = "xyz.wallpanel.app/.ui.activities.BrowserActivityNative"
ART = (8, 412, 72, 476)      # the mini player's art in the fake uiautomator dump
XML = f"""<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][960,480]">
<node index="1" resource-id="com.spotify.music:id/now_playing_bar_layout" bounds="[0,404][960,480]">
<node index="0" resource-id="com.spotify.music:id/now_playing_bar_artwork" content-desc="" bounds="[{ART[0]},{ART[1]}][{ART[2]},{ART[3]}]"/>
<node index="1" resource-id="com.spotify.music:id/now_playing_bar_play_pause" bounds="[880,412][944,476]"/>
</node></node></hierarchy>"""


class FakeEcho:
    """focus: 'wp' | 'main' | 'np'. The Spotify task's top is 'np' after the player was opened."""

    def __init__(self, focus="wp", state=3, video=True, playing=True, wp_portrait=False,
                 task_top="main", pause_on_leave=False, dump_ok=True):
        self.focus, self.state, self.video = focus, state if playing else 2, video
        self.wp_portrait, self.task_top = wp_portrait, task_top
        self.pause_on_leave, self.dump_ok = pause_on_leave, dump_ok
        self.running = True
        self.cmds = []
        self.locks = 0

    def act(self):
        return {"wp": WP, "main": MAIN, "np": NP}[self.focus]

    def disp(self):
        if self.focus == "np" and not self.video:
            size, rot = "480x960", 270
        elif self.focus == "wp" and self.wp_portrait:
            size, rot = "480x960", 270
        else:
            size, rot = "960x480", 0
        return (f"    init=960x480 195dpi cur={size} app={size}\n"
                f"  mCurrentFocus=Window{{f41d00f u0 {self.act()}}}\n"
                f"      mCurrentRotation=ROTATION_{rot}\n")

    def ms(self):
        if not self.running:
            return "  Sessions Stack - have 0 sessions:\n"
        return SESSION.format(state=self.state, desc="Episode 12, Some Podcast, Some Podcast")

    def sh(self, script, timeout=8.0):
        self.cmds.append(script)
        if script == se.DISPLAY_SH:
            return self.disp()
        if script.startswith(se.DISPLAY_SH + "; echo " + se.MARK):
            return self.disp() + se.MARK + "\n" + self.ms()
        if script == "dumpsys media_session":
            return self.ms()
        if script == se.LOCK_SH:
            self.locks += 1
            self.wp_portrait = False
            return ""
        if script == se.RAISE_SH:
            self.focus = self.task_top
            return ""
        if script == se.DUMP_SH:
            return XML if self.dump_ok and self.focus == "main" else "ERROR: could not get idle state.\n"
        if script.startswith("input tap "):
            x, y = map(int, script.split()[2:4])
            if self.focus == "main" and ART[0] <= x <= ART[2] and ART[1] <= y <= ART[3]:
                self.focus = self.task_top = "np"
            return ""
        if script == "input keyevent 4":
            if self.focus == "np":
                self.focus = self.task_top = "main"
            return ""
        if script.startswith("am start -n xyz.wallpanel"):
            if self.focus != "wp" and self.pause_on_leave:
                self.state = 2
            if self.focus == "np" and not self.video:
                self.wp_portrait = True          # Spotify's portrait sticks after it leaves
            self.focus = "wp"
            return ""
        if script == "input keyevent 126":
            self.state = 3
            return ""
        if script == "input keyevent 127":
            self.state = 2
            return ""
        raise AssertionError("unexpected adb command: " + script)


class Base(unittest.TestCase):
    def setUp(self):
        self.e = FakeEcho()
        se._sh = lambda script, timeout=8.0: self.e.sh(script, timeout)
        se._sleep = lambda s: None
        se._api = lambda: None
        self.kind = None
        se.item_kind = lambda: self.kind
        se._stop_video()
        self.logs = []
        se.log = self.logs.append
        self.raised_hook = []

    def use(self, **kw):
        self.e = FakeEcho(**kw)

    def taps(self):
        return [c for c in self.e.cmds if c.startswith("input tap") or c == "input keyevent 4"]


class ShowVideo(Base):
    def test_video_episode_opens_landscape_player(self):
        shown, msg = se.show_video(lambda: self.raised_hook.append(1))
        self.assertTrue(shown, msg)
        self.assertEqual(self.e.focus, "np")
        self.assertEqual(self.raised_hook, [1])               # mic guard hook ran before the raise
        self.assertEqual(self.taps(), ["input tap 40 444"])  # centre of the art node, not a guess
        self.assertIsNotNone(se.VIDEO["since"])
        self.assertNotIn("input keyevent 127", self.e.cmds)  # playback never touched
        self.assertNotIn("input keyevent 126", self.e.cmds)

    def test_paused_episode_still_opens(self):              # the wake word's duck pauses it first
        self.use(playing=False)
        self.assertTrue(se.show_video()[0])
        self.assertEqual(self.e.state, 2)

    def test_audio_episode_says_audio_only_and_goes_home(self):
        self.use(video=False)
        shown, msg = se.show_video()
        self.assertEqual((shown, msg), (False, "This one is audio only."))
        self.assertEqual(self.e.focus, "wp")
        self.assertFalse(self.e.wp_portrait)                 # rotation guard locked landscape again
        self.assertIn("input keyevent 4", self.e.cmds)       # left the portrait Now Playing first
        self.assertIsNone(se.VIDEO["since"])

    def test_music_track_is_audio_only_without_touching_the_screen(self):
        self.kind = "track"
        self.assertEqual(se.show_video(), (False, "This one is audio only."))
        self.assertNotIn(se.RAISE_SH, self.e.cmds)

    def test_nothing_playing(self):
        self.e.running = False
        self.assertEqual(se.show_video(), (False, "Nothing is playing on Spotify."))
        self.assertEqual(self.e.cmds, ["dumpsys media_session"])

    def test_already_showing(self):
        self.use(focus="np", task_top="np")
        self.assertEqual(se.show_video(), (True, "The video is already showing."))
        self.assertEqual(self.taps(), [])

    def test_task_already_on_player(self):                  # raise lands straight on the video player
        self.use(task_top="np")
        self.assertEqual(se.show_video(), (True, "Showing the video."))
        self.assertEqual(self.taps(), [])

    def test_portrait_now_playing_on_top_goes_back_then_taps(self):
        self.use(task_top="np", video=False)
        self.assertEqual(se.show_video(), (False, "This one is audio only."))
        self.assertEqual(self.taps(), ["input keyevent 4", "input tap 40 444", "input keyevent 4"])

    def test_no_dump_no_coordinates_no_blind_tap(self):
        self.use(dump_ok=False)
        old, se.ART_XY = se.ART_XY, ""
        try:
            with self.assertRaises(se.SpotifyError):
                se.show_video()
        finally:
            se.ART_XY = old
        self.assertEqual([c for c in self.e.cmds if c.startswith("input tap")], [])
        self.assertEqual(self.e.focus, "wp")

    def test_checked_coordinates_fallback(self):
        self.use(dump_ok=False)
        old, se.ART_XY = se.ART_XY, "40,444"
        try:
            self.assertTrue(se.show_video()[0])
        finally:
            se.ART_XY = old

    def test_find_art_bar_fallback(self):
        xml = XML.replace("now_playing_bar_artwork", "thing")
        self.assertEqual(se.find_art(xml), (38, 442))       # left square of the bar
        self.assertIsNone(se.find_art("ERROR: could not get idle state."))


class Return(Base):
    def test_return_keeps_playing_and_locks_landscape(self):
        self.use(focus="np", task_top="np")
        se._start_video("test")
        self.assertEqual(se.return_to_dashboard("voice"), "Back to the dashboard.")
        self.assertEqual(self.e.focus, "wp")
        self.assertEqual(self.e.state, 3)
        self.assertEqual(self.e.locks, 1)
        self.assertIsNone(se.VIDEO["since"])
        self.assertNotIn("force-stop", " ".join(self.e.cmds))

    def test_return_resumes_if_leaving_paused_it(self):
        self.use(focus="np", task_top="np", pause_on_leave=True)
        se.return_to_dashboard("voice")
        self.assertEqual(self.e.state, 3)
        self.assertIn("input keyevent 126", self.e.cmds)

    def test_return_leaves_paused_paused(self):
        self.use(focus="np", task_top="np", playing=False)
        se.return_to_dashboard("voice")
        self.assertEqual(self.e.state, 2)
        self.assertNotIn("input keyevent 126", self.e.cmds)

    def test_return_when_already_home_does_not_restart_wallpanel(self):
        self.use(wp_portrait=True)
        self.assertEqual(se.return_to_dashboard("voice"), "The dashboard is already in front.")
        self.assertFalse(any(c.startswith("am start") for c in self.e.cmds))
        self.assertFalse(self.e.wp_portrait)


class Rotation(Base):
    def test_fixes_portrait_with_wallpanel_in_front(self):
        self.use(wp_portrait=True)
        msg = se.rotation_guard()
        self.assertIn("landscape locked again", msg)
        self.assertFalse(self.e.wp_portrait)
        self.assertEqual(self.logs, [msg])

    def test_leaves_spotify_alone(self):
        self.use(focus="np", task_top="np", video=False)    # portrait Now Playing on purpose
        self.assertIsNone(se.rotation_guard())
        self.assertIsNone(se.rotation_guard(force=True))
        self.assertEqual(self.e.locks, 0)

    def test_nothing_to_do(self):
        self.assertIsNone(se.rotation_guard())
        self.assertEqual(self.e.locks, 0)

    def test_parse_display_real(self):
        out = ("    init=960x480 195dpi cur=480x960 app=480x901 rng=480x392-960x872\n"
               "  mCurrentFocus=Window{f41d00f u0 " + NP + "}\n"
               "      mCurrentRotation=ROTATION_270\n")
        d = se.parse_display(out)
        self.assertEqual(d, {"focus": NP, "size": (480, 960), "rotation": 270})
        self.assertFalse(se.is_video_player(d))
        self.assertIsNone(se.parse_display("  mCurrentFocus=null\n")["focus"])


class Watch(Base):
    def test_idle_tick_is_one_adb_call_and_fixes_rotation(self):
        self.use(wp_portrait=True)
        delay, _ = se.watch_tick(0)
        self.assertGreaterEqual(delay, 30)
        self.assertEqual(self.e.cmds[0], se.DISPLAY_SH)
        self.assertFalse(self.e.wp_portrait)
        self.e.cmds.clear()
        se.watch_tick(30)
        self.assertEqual(self.e.cmds, [se.DISPLAY_SH])       # all fine: exactly one call

    def test_auto_return_after_idle(self):
        self.use(focus="np", task_top="np", playing=False)
        se._start_video("test")
        se.VIDEO["since"] = 0
        se.watch_tick(10)                                  # idle clock starts
        self.assertEqual(self.e.focus, "np")
        se.watch_tick(10 + se.VIDEO_IDLE_S - 1)
        self.assertEqual(self.e.focus, "np")
        delay, msg = se.watch_tick(10 + se.VIDEO_IDLE_S)
        self.assertEqual(self.e.focus, "wp")
        self.assertTrue(any("back to the dashboard (not playing for" in m for m in self.logs), self.logs)
        self.assertEqual(self.e.state, 2)                   # paused stays paused

    def test_playing_resets_idle(self):
        self.use(focus="np", task_top="np", playing=False)
        se._start_video("test")
        se.watch_tick(0)
        self.e.state = 3
        se.watch_tick(100)
        self.e.state = 2
        se.watch_tick(110)
        se.watch_tick(110 + se.VIDEO_IDLE_S - 5)
        self.assertEqual(self.e.focus, "np")

    def test_cap(self):
        self.use(focus="np", task_top="np", playing=False)
        old = se.VIDEO_IDLE_S
        se.VIDEO_IDLE_S = 0                                 # idle return off: only the cap
        try:
            se._start_video("test")
            se.VIDEO["since"] = 0
            se.watch_tick(60)
            self.assertEqual(self.e.focus, "np")
            se.watch_tick(se.VIDEO_CAP_S)
            self.assertEqual(self.e.focus, "wp")
        finally:
            se.VIDEO_IDLE_S = old

    def test_while_playing_never_returns(self):
        self.use(focus="np", task_top="np")
        se._start_video("test")
        se.VIDEO["since"] = 0
        for t in range(0, 4 * 3600, 600):
            se.watch_tick(t)
        self.assertEqual(self.e.focus, "np")

    def test_touch_return_disarms_and_locks(self):
        self.use(focus="np", task_top="np")
        se._start_video("test")
        self.e.focus, self.e.wp_portrait = "wp", True
        se.watch_tick(5)
        self.assertIsNone(se.VIDEO["since"])
        self.assertFalse(self.e.wp_portrait)

    def test_video_opened_by_hand_arms_the_return(self):
        self.use(focus="np", task_top="np")
        delay, msg = se.watch_tick(0)
        self.assertIsNotNone(se.VIDEO["since"])
        self.assertEqual(delay, se.VIDEO_POLL_S)

    def test_tick_skips_while_a_command_runs(self):
        se._lock.acquire()
        try:
            import threading
            out = []
            t = threading.Thread(target=lambda: out.append(se.watch_tick(0)))
            t.start()
            t.join()
            self.assertEqual(out[0], (5.0, None))
        finally:
            se._lock.release()


if __name__ == "__main__":
    unittest.main(verbosity=1)
