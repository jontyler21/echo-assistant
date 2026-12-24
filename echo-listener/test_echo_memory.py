"""Tests for echo_memory (no device needed: adb is faked). Run: python3 -I -m pytest -q test_echo_memory.py
or python3 -I test_echo_memory.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_memory as em  # noqa: E402

M = em.MARK


def state_text(front="com.spotify.music/.MainActivity", avail=200000, wp=111, rend=222,
               inst=1, nice=0, kills=""):
    return (f"    mResumedActivity: ActivityRecord{{abc u0 {front} t5}}\n{M}\n"
            f"MemAvailable:     {avail} kB\nSwapTotal:  494900 kB\nSwapFree:  150000 kB\n{M}\n"
            f"wp={wp}\nrenderer={rend}\nwpnice={nice} wpcpuset=/foreground\ninstances={inst}\n{M}\n"
            + kills)


class FakeSteward(em.Steward):
    def __init__(self, replies, **kw):
        self.tmp = tempfile.mkdtemp()
        kw.setdefault("state_path", os.path.join(self.tmp, "state.json"))
        self.logs = []
        super().__init__(enabled=True, log=self.logs.append, **kw)
        self.replies = list(replies)
        self.calls = []
        self.t = 1000.0
        self.clock = lambda: self.t

    def _shell(self, script, timeout=6.0):
        self.calls.append(script)
        if script == em.STATE_SH:
            return self.replies.pop(0) if self.replies else state_text()
        return "ok"


class ParseTests(unittest.TestCase):
    def test_parse_state(self):
        st = em.parse_state(state_text(avail=123456, inst=4, nice=10))
        self.assertEqual(st["front_pkg"], "com.spotify.music")
        self.assertEqual(st["avail_kb"], 123456)
        self.assertEqual((st["wp"], st["renderer"], st["instances"], st["wpnice"]), (111, 222, 4, 10))

    def test_parse_empty(self):
        st = em.parse_state("")
        self.assertIsNone(st["front_pkg"])
        self.assertEqual(st["kills"], [])

    def test_parse_kills(self):
        txt = ("1795274408.915   452   467 I am_proc_died: [0,16735,xyz.wallpanel.app,200,4]\n"
               "1795274409.000   452   467 I am_kill : [0,22429,com.spotify.music,0,stop com.spotify.music due to from pid 23443]\n"
               "1795274410.000   186   186 I killinfo: [1726,10155,945,0,1,2,3]\n")
        k = em.parse_kills(txt)
        self.assertEqual([e["tag"] for e in k], ["am_proc_died", "am_kill", "killinfo"])
        self.assertEqual(k[1]["pkg"], "com.spotify.music")
        self.assertEqual(k[2]["pid"], 1726)


class StewardTests(unittest.TestCase):
    def test_slim_when_spotify_in_front_then_unslim_on_dashboard(self):
        s = FakeSteward([state_text(), state_text(front=em.WALLPANEL)])
        s.check_sync()
        self.assertTrue(s.slimmed)
        self.assertTrue(os.path.exists(s.state_path))
        self.assertTrue(any("/dev/cpuset/background/tasks" in c and "111 222" in c and "renice -n $((10-n))" in c for c in s.calls))
        self.assertTrue(any("am kill-all" in c for c in s.calls))
        s.check_sync()
        self.assertIsNone(s.slimmed)
        self.assertFalse(os.path.exists(s.state_path))
        self.assertTrue(any("/dev/cpuset/foreground/tasks" in c and em.NICE_FILE in c for c in s.calls))

    def test_no_action_when_dashboard_in_front(self):
        s = FakeSteward([state_text(front=em.WALLPANEL)])
        s.check_sync()
        self.assertIsNone(s.slimmed)
        self.assertEqual(s.calls, [em.STATE_SH])

    def test_recover_undoes_saved_state(self):
        s = FakeSteward([state_text(front=em.WALLPANEL), state_text(front=em.WALLPANEL)])
        with open(s.state_path, "w") as f:
            json.dump({"slimmed": {"pids": [999], "blanked": False}}, f)
        s.recover_sync()
        self.assertIsNone(s.slimmed)
        self.assertFalse(os.path.exists(s.state_path))
        undo = [c for c in s.calls if "/dev/cpuset/foreground/tasks" in c]
        self.assertTrue(undo and "999" in undo[0] and "111" in undo[0])

    def test_kill_cooldown(self):
        s = FakeSteward([])
        s._trim("a", True)
        s._trim("b", True)
        self.assertEqual(sum("am kill-all" in c for c in s.calls), 1)
        s.t += s.cooldown + 1
        s._trim("c", True)
        self.assertEqual(sum("am kill-all" in c for c in s.calls), 2)

    def test_kill_cached_off(self):
        os.environ["ECHO_MEM_KILL_CACHED"] = "0"
        try:
            s = FakeSteward([])
        finally:
            del os.environ["ECHO_MEM_KILL_CACHED"]
        s._trim("x", True)
        self.assertFalse(any("kill-all" in c for c in s.calls))
        self.assertTrue(any("send-trim-memory" in c for c in s.calls))

    def test_never_kills_by_pid(self):
        s = FakeSteward([state_text(avail=50000), state_text(avail=50000)])
        s.check_sync()
        s.t += 1000
        s.check_sync()
        for c in s.calls:
            self.assertNotRegex(c, r"\bkill -|am force-stop|kill -9|kill -STOP")

    def test_home_dedupes_stacked_dashboards(self):
        s = FakeSteward([state_text(front=em.WALLPANEL, inst=4)])
        s.slimmed = {"pids": [111], "blanked": False}
        s.home_sync()
        self.assertTrue(any("-f 0x10008000" in c for c in s.calls))
        self.assertTrue(any("4 stacked" in l for l in s.logs))

    def test_home_single_dashboard_no_relaunch(self):
        s = FakeSteward([state_text(front=em.WALLPANEL, inst=1)])
        s.home_sync()
        self.assertFalse(any("0x10008000" in c for c in s.calls))

    def test_blank_option_publishes_and_restores(self):
        os.environ["ECHO_MEM_BLANK"] = "1"
        pub = []
        try:
            s = FakeSteward([state_text(), state_text(front=em.WALLPANEL)], publish=pub.append,
                            dashboard_url="http://x/dash.html")
        finally:
            del os.environ["ECHO_MEM_BLANK"]
        s.check_sync()
        s.check_sync()
        self.assertEqual([json.loads(p)["url"] for p in pub], ["about:blank", "http://x/dash.html"])

    def test_disabled_is_noop(self):
        os.environ["ECHO_MEM"] = "0"
        try:
            s = em.Steward(log=lambda m: None)
        finally:
            del os.environ["ECHO_MEM"]
        self.assertFalse(s.enabled)
        s.start(); s.before_heavy_app(); s.on_home(); s.on_wake(); s.on_done()   # must not touch adb

    def test_kill_of_spotify_is_logged_once_after_first_read(self):
        k = "1795274409.000   452   467 I am_kill : [0,22429,com.spotify.music,0,lmk]\n"
        k2 = k + "1795274500.000   452   467 I am_proc_died: [0,30000,com.spotify.music,0,4]\n"
        s = FakeSteward([state_text(front=em.WALLPANEL, kills=k), state_text(front=em.WALLPANEL, kills=k2),
                         state_text(front=em.WALLPANEL, kills=k2)])
        s.check_sync(); s.check_sync(); s.check_sync()
        kills = [l for l in s.logs if "KILL" in l]
        self.assertEqual(len(kills), 1)
        self.assertIn("30000", kills[0])

    def test_shell_errors_do_not_raise(self):
        s = FakeSteward([])
        def boom(*a, **k):
            raise RuntimeError("adb gone")
        s._shell = boom
        self.assertIsNone(s._safe(s.check_sync, "tick"))
        self.assertTrue(any("failed" in l for l in s.logs))

    def test_reapply_after_wallpanel_restart(self):
        s = FakeSteward([state_text(), state_text(wp=333, rend=444, nice=0)])
        s.check_sync()
        s.check_sync()
        self.assertTrue(any("333 444" in c and "background" in c for c in s.calls))


if __name__ == "__main__":
    unittest.main()
