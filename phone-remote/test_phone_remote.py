"""Unit tests: auth, rate limit + lockout, CSRF/host checks, volume cap, routing, dog panel, camera grants. No network, no devices.
Run:  python3 -I test_phone_remote.py"""
import os
import stat
import sys
import tempfile
import unittest

import atexit  # noqa: E402
import shutil  # noqa: E402

# 2026-11-27: never write the real audit log (hc_dog.py reads it); point state at a temp dir.
_TMP_STATE = tempfile.mkdtemp(prefix="pr-test-state-")
os.environ["PR_STATE_DIR"] = _TMP_STATE
atexit.register(shutil.rmtree, _TMP_STATE, True)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, "/opt/echo-assistant/echo-listener")
import pr_core as core  # noqa: E402
import voice_commands as vc  # noqa: E402
from echo_wakename import NOCTI, WakeName  # noqa: E402


class TokenFile(unittest.TestCase):
    def test_create_modes_and_rotate(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "conf", "token")
            core.write_token(p)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode), 0o700)
            t1 = core.read_token(p)
            self.assertGreaterEqual(len(t1), 43)
            core.write_token(p)
            self.assertNotEqual(t1, core.read_token(p))

    def test_refuses_loose_modes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "conf", "token")
            core.write_token(p)
            os.chmod(p, 0o644)
            with self.assertRaises(PermissionError):
                core.read_token(p)


class Cookies(unittest.TestCase):
    def setUp(self):
        self.a = core.Auth("x" * 43)

    def test_token_compare(self):
        self.assertTrue(self.a.check_token("x" * 43))
        for bad in ("x" * 42, "", None, 5, "y" * 43, "x" * 500):
            self.assertFalse(self.a.check_token(bad))

    def test_cookie_roundtrip_and_tamper(self):
        c = self.a.make_cookie()
        self.assertTrue(self.a.check_cookie(c))
        payload, mac = c.split(".")
        self.assertIsNone(self.a.check_cookie(payload + "." + mac[:-2] + ("AA" if mac[-2:] != "AA" else "BB")))
        self.assertIsNone(self.a.check_cookie(payload[:-1] + "." + mac))
        self.assertIsNone(self.a.check_cookie("garbage"))
        self.assertIsNone(self.a.check_cookie(None))
        self.assertNotIn("x" * 10, c)          # the token itself is never in the cookie

    def test_expiry(self):
        c = self.a.make_cookie(now=1000.0)
        self.assertIsNone(self.a.check_cookie(c, now=1000.0 + 91 * 86400))

    def test_rotation_signs_out(self):
        c = self.a.make_cookie()
        self.assertIsNone(core.Auth("z" * 43).check_cookie(c))

    def test_cookie_header_flags(self):
        h = core.cookie_header("v")
        for flag in ("HttpOnly", "SameSite=Strict", "Secure", "Path=/"):
            self.assertIn(flag, h)
        self.assertEqual(core.parse_cookie("a=1; pr_s=abc.def; b=2"), "abc.def")


class Csrf(unittest.TestCase):
    O = {"https://echo-host.example.ts.net:8443"}

    def test_post_rules(self):
        ok = "https://echo-host.example.ts.net:8443"
        self.assertTrue(core.post_ok("POST", ok, "1", "same-origin", self.O))
        self.assertFalse(core.post_ok("POST", None, "1", "same-origin", self.O))
        self.assertFalse(core.post_ok("POST", "https://evil.example", "1", None, self.O))
        self.assertFalse(core.post_ok("POST", ok, None, "same-origin", self.O))
        self.assertFalse(core.post_ok("POST", ok, "1", "cross-site", self.O))
        self.assertTrue(core.post_ok("GET", None, None, None, self.O))

    def test_host(self):
        hosts = {"echo-host.example.ts.net:8443", "127.0.0.1:5190"}
        self.assertTrue(core.host_ok("127.0.0.1:5190", hosts))
        self.assertFalse(core.host_ok("192.0.2.20:5190", hosts))
        self.assertFalse(core.host_ok(None, hosts))


class Limits(unittest.TestCase):
    def setUp(self):
        self.t = [0.0]
        self.rl = core.RateLimiter(clock=lambda: self.t[0])

    def test_bucket(self):
        n = sum(self.rl.allow("a", "voice") for _ in range(20))
        self.assertEqual(n, 6)
        self.t[0] += 10.0                 # 0.1/s refill -> one more
        self.assertTrue(self.rl.allow("a", "voice"))
        self.assertFalse(self.rl.allow("a", "voice"))
        self.assertTrue(self.rl.allow("b", "voice"))   # per client

    def test_lockout_and_expiry(self):
        for _ in range(4):
            self.rl.fail("a")
        self.assertFalse(self.rl.locked("a"))
        self.rl.fail("a")
        self.assertTrue(self.rl.locked("a"))
        self.assertFalse(self.rl.locked("b"))
        self.t[0] += 901
        self.assertFalse(self.rl.locked("a"))

    def test_global_lockout(self):
        for i in range(20):
            self.rl.fail(f"c{i}")
        self.assertTrue(self.rl.locked("fresh-client"))
        self.t[0] += 3601
        self.assertFalse(self.rl.locked("fresh-client"))


class Volume(unittest.TestCase):
    def test_single_steps(self):
        self.assertEqual(core.step_target("up", 8, 15), (9, "ok"))
        self.assertEqual(core.step_target("down", 8, 15), (7, "ok"))

    def test_never_above_cap(self):
        self.assertEqual(core.step_target("up", 14, 15), (15, "ok"))
        self.assertEqual(core.step_target("up", 15, 15), (None, "cap"))
        self.assertEqual(core.step_target("up", 10, 10), (None, "cap"))
        self.assertEqual(core.step_target("up", 12, 10), (None, "cap"))   # already over: never raised
        for cap in range(1, 16):
            for cur in range(0, 16):
                t, _ = core.step_target("up", cur, cap)
                self.assertTrue(t is None or (t <= cap and t == cur + 1))

    def test_unknown_and_floor(self):
        self.assertEqual(core.step_target("up", None, 15), (None, "unknown"))
        self.assertEqual(core.step_target("down", None, 15), (None, "unknown"))
        self.assertEqual(core.step_target("down", 1, 15), (None, "floor"))

    def test_spoken_set(self):
        self.assertEqual(core.set_target(3, 9, 15), (3, "ok"))
        self.assertEqual(core.set_target(15, 6, 15), (10, "cap"))       # at most +4
        self.assertEqual(core.set_target(14, 12, 13), (13, "cap"))
        self.assertEqual(core.set_target(14, 13, 13), (None, "cap"))
        self.assertEqual(core.set_target(5, None, 15), (None, "unknown"))

    def test_pct_mapping(self):
        for lvl in range(16):
            self.assertEqual(core.pct_to_level(core.level_to_pct(lvl)), lvl)
        self.assertEqual(core.pct_to_level(100), 15)

    def test_cap_env(self):
        os.environ["PR_VOLUME_CAP"] = "40"
        try:
            self.assertEqual(core.volume_cap(), 15)
        finally:
            del os.environ["PR_VOLUME_CAP"]


class Approvals(unittest.TestCase):
    def test_policy(self):
        d = vc.is_destructive
        self.assertTrue(core.approval_allowed("deny", "delete the repo?", d))
        self.assertFalse(core.approval_allowed("approve", "Run git push --force?", d))
        self.assertTrue(core.approval_allowed("approve", "Read the log file?", d))
        self.assertFalse(core.approval_allowed("maybe", "x", d))


class Fake:
    def __init__(self, pending=False):
        self.calls = []
        self.pending = pending

    def music(self, cmd):
        self.calls.append(("music", cmd))
        return "ok " + cmd

    def play(self, q, raw):
        self.calls.append(("play", q))
        return "Playing " + q

    def spotify_pending(self):
        return self.pending

    def spotify_followup(self, text):
        return "Playing the podcast." if "podcast" in text else None

    def volume(self, d, level=None):
        self.calls.append(("volume", d, level))
        return "vol"

    def dog_status(self):
        return {"paused": False, "camera_ok": True, "state": {"dog_visible": False, "activity": "absent"}}

    def dog_switch(self, on):
        self.calls.append(("dog", on))


class Routing(unittest.TestCase):
    def r(self, text, fake=None):
        f = fake or Fake()
        return core.Router(f, vc).handle(text), f

    def test_music(self):
        (rep, lab), f = self.r("pause the music")
        self.assertEqual(lab, "music:pause")
        (rep, lab), f = self.r("Hey Jarvis, next song.")
        self.assertEqual(f.calls, [("music", "next")])
        (rep, lab), f = self.r("play the red hot chili peppers")
        self.assertEqual(f.calls[0][0], "play")

    def test_the_name_in_front(self):
        for text in ("Hey Nocti, next song.", "Nocti, next song", "Listen, Nocti. Next song."):
            f = Fake()
            core.Router(f, vc, heard=WakeName(NOCTI).heard).handle(text)
            self.assertEqual(f.calls, [("music", "next")], text)

    def test_volume_goes_through_cap_path(self):
        (rep, lab), f = self.r("turn the music up")
        self.assertEqual(f.calls, [("volume", "up", None)])
        (rep, lab), f = self.r("music volume 6")
        self.assertEqual(f.calls, [("volume", "set", 6)])

    def test_dog(self):
        (rep, lab), f = self.r("where is the dog")
        self.assertEqual(lab, "voice:dog.where")
        (rep, lab), f = self.r("pause dog watching")
        self.assertEqual(f.calls, [("dog", False)])

    def test_no_ha_fallback_and_no_screen(self):
        (rep, lab), f = self.r("turn on the kitchen light")
        self.assertEqual((rep, lab), (core.NOT_HERE, "other"))
        self.assertEqual(f.calls, [])
        (rep, lab), f = self.r("go home")
        self.assertEqual(lab, "screen")

    def test_followup_first(self):
        (rep, lab), f = self.r("the podcast", Fake(pending=True))
        self.assertEqual(lab, "spotify.followup")

    def test_repeat(self):
        rt = core.Router(Fake(), vc)
        rt.handle("pause the music")
        self.assertEqual(rt.handle("say that again")[0], "ok pause")


class DogPanel(unittest.TestCase):
    def test_dog_view_keeps_text_fields_only(self):
        st = {"now": "2026-11-23T18:01:15+00:00", "paused": False, "camera_ok": True, "dark": False, "luma": 170,
              "state": {"dog_visible": True, "activity": "lying", "region": "bed", "box": [1, 2, 3, 4],
                        "score": 0.9, "last_seen": "2026-11-23T18:00:00+00:00"},
              "regions": {"bed": [[0, 0]]}, "bed": {"on": True, "minutes": 12}, "timeline": [{"t": "x"}],
              "stats": {"cpu_pct": 7}}
        v = core.dog_view(st)
        self.assertEqual(v["region"], "bed")
        self.assertTrue(v["bed_on"] and v["bed_marked"] and v["visible"])
        self.assertEqual(v["bed_minutes"], 12)
        for k in ("box", "score", "timeline", "stats", "luma"):
            self.assertNotIn(k, v)
        self.assertEqual(core.dog_view(None), {"ok": False})
        self.assertEqual(core.dog_view({"bed": {"minutes": "junk"}})["bed_minutes"], 0)


class CameraGrants(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.g = core.CameraGrants(ttl=90, clock=lambda: self.t[0])

    def test_no_grant_or_bogus_grant(self):
        self.assertFalse(self.g.use(None, "100.1.1.1"))
        self.assertFalse(self.g.use("", "100.1.1.1"))
        self.assertFalse(self.g.use("x" * 32, "100.1.1.1"))

    def test_grant_works_for_its_client_only(self):
        tok = self.g.issue("100.1.1.1")
        self.assertTrue(self.g.use(tok, "100.1.1.1"))
        self.assertFalse(self.g.use(tok, "100.2.2.2"))

    def test_expired_grant_refused_and_frame_dropped(self):
        tok = self.g.issue("100.1.1.1")
        self.assertTrue(self.g.use(tok, "100.1.1.1"))
        self.g.hold(tok, "100.1.1.1", b"\xff\xd8frame")
        self.assertEqual(self.g.frame(tok, "100.1.1.1"), b"\xff\xd8frame")
        self.t[0] += 91
        self.assertFalse(self.g.use(tok, "100.1.1.1"))
        self.assertIsNone(self.g.frame(tok, "100.1.1.1"))
        self.assertEqual(self.g.grants, {})

    def test_use_limit_and_revoke(self):
        tok = self.g.issue("100.1.1.1")
        for _ in range(core.CameraGrants.MAX_USES):
            self.assertTrue(self.g.use(tok, "100.1.1.1"))
        self.assertFalse(self.g.use(tok, "100.1.1.1"))
        tok2 = self.g.issue("100.1.1.1")
        self.g.hold(tok2, "100.1.1.1", b"f")
        self.g.revoke(tok2, "100.1.1.1")
        self.assertFalse(self.g.use(tok2, "100.1.1.1"))
        self.assertIsNone(self.g.frame(tok2, "100.1.1.1"))

    def test_ttl_clamped_and_grants_bounded(self):
        self.assertEqual(core.CameraGrants(ttl=99999).ttl, 300.0)
        toks = [self.g.issue("100.1.1.1") for _ in range(10)]
        self.assertLessEqual(len(self.g.grants), core.CameraGrants.MAX_GRANTS)
        self.assertTrue(self.g.use(toks[-1], "100.1.1.1"))


class CameraPowerTest(unittest.TestCase):
    """The camera app runs only while a grant is live; every failure ends with it stopped."""

    def setUp(self):
        self.t = [1000.0]
        self.clock = lambda: self.t[0]
        self.g = core.CameraGrants(ttl=90, clock=self.clock)
        self.calls = []
        self.start_ok, self.ready_ok, self.stop_ok = True, True, True

        def start():
            self.calls.append("start")
            return self.start_ok

        def stop():
            self.calls.append("stop")
            return self.stop_ok

        def ready():
            return self.ready_ok

        def sleep(s):
            self.t[0] += s
        self.p = core.CameraPower(start, stop, ready, self.g, clock=self.clock, sleep=sleep)

    def test_off_by_default_and_no_start_without_grant(self):
        self.assertEqual(self.p.state, "off")
        self.p.turn_on()
        self.assertEqual(self.calls, [])

    def test_grant_starts_once_and_expiry_stops(self):
        self.g.issue("c1")
        self.p.turn_on()
        self.p.turn_on()
        self.assertEqual((self.p.state, self.calls), ("live", ["start"]))
        self.assertFalse(self.p.settle())          # grant still live: stays on
        self.t[0] += 91
        self.assertTrue(self.p.settle())
        self.assertEqual((self.p.state, self.calls), ("off", ["start", "stop"]))

    def test_revoke_stops_only_when_no_grant_left(self):
        a, b = self.g.issue("c1"), self.g.issue("c1")
        self.p.turn_on()
        self.g.revoke(a, "c1")
        self.assertFalse(self.p.settle())
        self.g.revoke(b, "c1")
        self.assertTrue(self.p.settle())
        self.assertEqual(self.calls[-1], "stop")

    def test_start_failure_fails_closed(self):
        self.g.issue("c1")
        self.start_ok = False
        self.p.turn_on()
        self.assertEqual((self.p.state, self.calls), ("failed", ["start", "stop"]))

    def test_no_picture_fails_closed(self):
        self.g.issue("c1")
        self.ready_ok = False
        self.p.turn_on()
        self.assertEqual(self.p.state, "failed")
        self.assertEqual(self.calls, ["start", "stop"])

    def test_start_exception_fails_closed(self):
        self.g.issue("c1")

        def boom():
            raise OSError("adb gone")
        self.p._start = boom
        self.p.turn_on()
        self.assertEqual((self.p.state, self.calls), ("failed", ["stop"]))

    def test_ready_polled_quickly_while_starting(self):
        """Faster camera start: the picture check repeats every POLL_S, not every second."""
        self.g.issue("c1")
        seen = []

        def ready():
            seen.append(self.t[0])
            return len(seen) >= 3
        self.p._ready = ready
        self.p.turn_on()
        self.assertEqual(self.p.state, "live")
        self.assertLessEqual(core.CameraPower.POLL_S, 0.5)
        self.assertAlmostEqual(seen[-1] - seen[0], 2 * core.CameraPower.POLL_S)

    def test_sweep_always_stops(self):
        self.assertTrue(self.p.sweep())
        self.assertEqual(self.calls, ["stop"])

    def test_stop_not_confirmed_is_reported(self):
        self.g.issue("c1")
        self.p.turn_on()
        self.stop_ok = False
        self.t[0] += 91
        self.assertFalse(self.p.settle())
        self.assertIn("app may still run", self.p.error)

    def test_extend_needs_live_grant_and_is_capped(self):
        tok = self.g.issue("c1")
        self.t[0] += 60
        self.assertAlmostEqual(self.g.extend(tok, "c1"), 90)
        self.assertIsNone(self.g.extend(tok, "c2"))
        ends = []
        while self.g.left(tok, "c1") is not None:
            self.t[0] += 80
            left = self.g.extend(tok, "c1")
            if left is not None:
                ends.append(self.t[0] + left)
        self.assertLessEqual(max(ends), 1000 + core.CameraGrants.MAX_TOTAL + 0.01)
        self.assertIsNone(self.g.extend(tok, "c1"))
        self.assertFalse(self.g.live())

    def test_one_live_view_per_grant(self):
        tok = self.g.issue("c1")
        self.assertTrue(self.g.open_stream(tok, "c1"))
        self.assertFalse(self.g.open_stream(tok, "c1"))
        self.g.close_stream(tok, "c1")
        self.assertTrue(self.g.open_stream(tok, "c1"))
        self.assertFalse(self.g.open_stream(tok, "c2"))

    def test_restart_runs_start_path_only_with_grant(self):
        self.assertFalse(self.p.restart())                   # no grant: nothing starts
        self.assertEqual(self.calls, [])
        self.g.issue("c1")
        self.p.turn_on()
        self.assertTrue(self.p.restart())                    # live but proxy says off: same start path again
        self.assertEqual((self.p.state, self.calls), ("live", ["start", "start"]))


class LiveViewReconnect(unittest.TestCase):
    """Handler.live_view with stub sockets: reconnects while the grant is valid, quiet when the phone leaves."""

    def setUp(self):
        import io
        import types
        import phone_remote as pr
        self.pr = pr
        old = (pr.LIVE_RETRY, pr.LIVE_FPS)
        self.addCleanup(lambda: setattr(pr, "LIVE_RETRY", old[0]) or setattr(pr, "LIVE_FPS", old[1]))
        pr.LIVE_RETRY = (0.0, 0.0, 0.0)
        pr.LIVE_FPS = 1e9
        self.t = [1000.0]
        self.g = core.CameraGrants(ttl=90, clock=lambda: self.t[0])
        self.starts = 0

        def start():
            self.starts += 1
            return True
        self.power = core.CameraPower(start, lambda: True, lambda: True, self.g, clock=lambda: self.t[0],
                                      sleep=lambda s: None)
        self.tok = self.g.issue("c1")
        self.power.turn_on()
        self.starts = 0
        self.opened, self.off = 0, False
        outer = self

        class B:
            def camera_frames(self):
                outer.opened += 1
                n = outer.opened
                if n == 1:
                    yield b"F1"
                    raise ConnectionResetError("proxy restarted")
                if n == 2:
                    raise OSError("refused")
                yield b"F3"
                yield b"F4"
                outer.g.revoke(outer.tok, "c1")             # the grant ends: loop must stop
                yield b"F5"

            def camera_off(self):
                return outer.off

        class W(io.BytesIO):
            fail = False

            def write(self, b):
                if self.fail:
                    raise BrokenPipeError()
                return super().write(b)
        self.W = W
        h = types.SimpleNamespace()
        h.app = types.SimpleNamespace(cam=self.g, power=self.power, b=B())
        h.headers = {"Sec-Fetch-Site": "same-origin"}
        h.client = lambda: "c1"
        h.user = lambda: "u"
        h.deny = lambda code, why: setattr(h, "denied", (code, why))
        h.send_response = lambda code: None
        h.send_header = lambda k, v: None
        h.end_headers = lambda: None
        h.wfile = W()
        self.h = h

    def test_reconnects_then_ends_with_grant(self):
        self.pr.Handler.live_view(self.h, self.tok)
        out = self.h.wfile.getvalue()
        self.assertEqual((self.opened, out.count(b"--frame")), (3, 3))     # F1, F3, F4 got through two drops
        self.assertEqual(self.starts, 0)                                    # camera app not touched

    def test_camera_off_with_grant_uses_start_path(self):
        self.off = True
        self.pr.Handler.live_view(self.h, self.tok)
        self.assertGreaterEqual(self.starts, 1)

    def test_gives_up_after_the_retries(self):
        class Dead:
            def camera_frames(s):
                raise OSError("down")
                yield b""

            def camera_off(s):
                return False
        self.h.app.b = Dead()
        self.pr.Handler.live_view(self.h, self.tok)                         # must return, not spin
        self.assertEqual(self.g.grants and self.g.live(), True)

    def test_phone_leaving_is_quiet(self):
        self.h.wfile.fail = True
        self.pr.Handler.live_view(self.h, self.tok)                         # no exception escapes
        self.assertTrue(self.g.open_stream(self.tok, "c1"))       # stream slot was released

    def test_server_handle_error_ignores_broken_pipe(self):
        try:
            raise BrokenPipeError()
        except BrokenPipeError:
            self.pr.Server.handle_error(object(), None, ("127.0.0.1", 1))   # silent, no traceback


class WebRtcRoutes(unittest.TestCase):
    """Handler.webrtc_offer / webrtc_stop and the snapshot fallback, with a stub backend: no network."""

    def setUp(self):
        import threading
        import types
        import phone_remote as pr
        self.pr = pr
        self.t = [1000.0]
        self.g = core.CameraGrants(ttl=90, clock=lambda: self.t[0])
        self.power = core.CameraPower(lambda: True, lambda: True, lambda: True, self.g, clock=lambda: self.t[0], sleep=lambda s: None)
        self.tok = self.g.issue("c1")
        self.power.turn_on()
        self.made, outer = [], self

        class Sess:
            def __init__(s, sdp, alive):
                s.sdp, s.alive, s.closed = sdp, alive, threading.Event()
                s.answer, s.candidates = "v=0\r\nA", [{"candidate": "candidate:1 1 tcp 1 100.1.2.3 18555 typ host", "sdpMid": None, "sdpMLineIndex": 0}]

            def close(s):
                s.closed.set()

        class B:
            webrtc_supported = True
            fail = None

            def webrtc(s, sdp, alive):
                if s.fail:
                    raise s.fail
                outer.made.append(Sess(sdp, alive))
                return outer.made[-1]

            def camera_frame(s):
                return b"\xff\xd8FRESH\xff\xd9"
        h = types.SimpleNamespace()
        h.app = types.SimpleNamespace(cam=self.g, power=self.power, b=B(), rtc={}, rtc_lock=threading.Lock(),
                                      rl=types.SimpleNamespace(allow=lambda c, k: True), ptz=None, wake=threading.Event())
        h.headers = {core.CAMERA_HEADER: self.tok}
        h.client = lambda: "c1"
        h.user = lambda: "u"
        h.body_json = {"sdp": "v=0\r\nOFFER"}
        h.json_body = lambda limit=None: h.body_json
        h.deny = lambda code, why: setattr(h, "out", (code, why))
        h.send = lambda code, obj, *a: setattr(h, "out", (code, obj))
        h._rtc_drop = lambda grant: pr.Handler._rtc_drop(h, grant)
        self.h = h

    def offer(self):
        self.pr.Handler.webrtc_offer(self.h)
        return self.h.out

    def test_offer_returns_answer_and_candidates_and_keeps_the_session(self):
        code, body = self.offer()
        self.assertEqual((code, body["ok"], body["answer"]), (200, True, "v=0\r\nA"))
        self.assertEqual(len(body["candidates"]), 1)
        self.assertIs(self.h.app.rtc[self.tok], self.made[0])
        self.assertEqual(self.made[0].sdp, "v=0\r\nOFFER")
        self.assertTrue(self.made[0].alive())

    def test_session_alive_follows_the_grant(self):
        self.offer()
        self.g.revoke(self.tok, "c1")
        self.assertFalse(self.made[0].alive())

    def test_a_second_offer_replaces_the_first(self):
        self.offer()
        self.offer()
        self.assertTrue(self.made[0].closed.is_set())
        self.assertFalse(self.made[1].closed.is_set())
        self.assertIs(self.h.app.rtc[self.tok], self.made[1])

    def test_needs_a_grant_from_this_client(self):
        self.h.client = lambda: "c2"
        self.assertEqual(self.offer(), (403, "camera not confirmed"))
        self.h.client = lambda: "c1"
        self.h.headers = {}
        self.assertEqual(self.offer(), (403, "camera not confirmed"))
        self.assertEqual(self.made, [])

    def test_needs_the_camera_on(self):
        self.power.state = "off"
        self.assertEqual(self.offer()[0], 409)
        self.assertEqual(self.made, [])

    def test_rejects_a_bad_offer(self):
        for body in (None, {}, {"sdp": 5}, {"sdp": "hello"}, {"sdp": "v=0" + "x" * self.pr.pr_ha.RTC_MAX_OFFER}):
            self.h.body_json = body
            self.assertEqual(self.offer(), (400, "bad offer"))
        self.assertEqual(self.made, [])

    def test_backend_without_webrtc_is_404(self):
        self.h.app.b.webrtc_supported = False
        self.assertEqual(self.offer()[0], 404)

    def test_home_assistant_failure_is_a_soft_no(self):
        self.h.app.b.fail = OSError("refused")
        code, body = self.offer()
        self.assertEqual((code, body["ok"]), (200, False))
        self.assertEqual(self.h.app.rtc, {})

    def test_stop_ends_the_session(self):
        self.offer()
        self.h.body_json = {"why": "timeout <checking>"}
        self.pr.Handler.webrtc_stop(self.h)
        self.assertEqual(self.h.out, (200, {"ok": True, "ended": True}))
        self.assertTrue(self.made[0].closed.is_set())
        self.assertNotIn(self.tok, self.h.app.rtc)

    def test_stop_needs_the_grant(self):
        self.offer()
        self.h.headers = {}
        self.pr.Handler.webrtc_stop(self.h)
        self.assertEqual(self.h.out[0], 403)
        self.assertFalse(self.made[0].closed.is_set())

    def test_snapshot_save_takes_a_fresh_still_when_no_frame_is_held(self):
        saved = []
        old = self.pr.save_frame
        self.addCleanup(setattr, self.pr, "save_frame", old)
        self.pr.save_frame = lambda f: saved.append(f) or "x.jpg"
        self.pr.Handler.dog_post(self.h, "/api/dog/snapshot/save")
        self.assertEqual((self.h.out[0], saved), (200, [b"\xff\xd8FRESH\xff\xd9"]))
        self.h.headers = {}
        self.pr.Handler.dog_post(self.h, "/api/dog/snapshot/save")
        self.assertEqual((self.h.out[0], len(saved)), (403, 1))        # still no grant, no picture


class MusicHandOff(unittest.TestCase):
    """Play on phone: transfer playback only to a device Spotify lists right now."""

    def setUp(self):
        import threading
        import phone_remote as pr
        calls = self.calls = []

        class SH:
            DEVICE_NAME = "Echo Show 5"
            devices = [{"id": "e1", "name": "Echo Show 5", "type": "Speaker", "is_active": True},
                       {"id": "p1", "name": "Phone", "type": "Smartphone", "is_active": False},
                       {"id": "r1", "name": "Locked TV", "type": "TV", "is_restricted": True}]

            @staticmethod
            def _api(method, path, params=None, body=None):
                calls.append((method, path, body))
                return {"devices": SH.devices} if path == "/me/player/devices" else None

        class SE:
            @staticmethod
            def _api():
                return SH
        b = object.__new__(pr.Backends)
        b.se, b._lock, b._vol = SE, threading.Lock(), None
        self.b = b

    def test_lists_devices_without_restricted(self):
        ds = self.b.music_devices()["devices"]
        self.assertEqual([d["id"] for d in ds], ["e1", "p1"])
        self.assertTrue(ds[0]["echo"] and not ds[1]["echo"])

    def test_transfer_to_phone_and_back(self):
        name, reply = self.b.music_transfer("p1")
        self.assertEqual(name, "Phone")
        self.assertIn(("PUT", "/me/player", {"device_ids": ["p1"], "play": True}), self.calls)
        name, _ = self.b.music_transfer(None, to_echo=True)
        self.assertEqual(name, "Echo Show 5")
        self.assertEqual(self.calls[-1], ("PUT", "/me/player", {"device_ids": ["e1"], "play": True}))

    def test_unknown_or_restricted_device_refused(self):
        for dev in ("nope", "r1"):
            name, reply = self.b.music_transfer(dev)
            self.assertIsNone(name)
            self.assertIn("not online", reply)
        self.assertFalse(any(c[0] == "PUT" for c in self.calls))



class FakeHA:
    def __init__(self):
        self.calls = []
        self.todo = []

    def service(self, domain, service, data, response=False):
        self.calls.append((domain, service, dict(data)))
        if service == "get_items":
            return {"service_response": {"todo.shopping_list": {"items": [{"summary": x} for x in self.todo]}}}
        if service == "add_item":
            self.todo.append(data["item"])
        return {}

    def state(self, entity):
        return {"state": "on", "attributes": {"current_activity": "com.google.android.youtube.tvunplugged"}}


class HomeCommands(unittest.TestCase):
    """2026-11-27: typed/spoken TV, shopping list and scene phrases go through the listener's own matchers."""

    def setUp(self):
        import echo_lists
        import echo_tv
        import pr_home
        self.ha = FakeHA()
        h = pr_home.Home.__new__(pr_home.Home)
        h.tvm, h.lm, h.log = echo_tv, echo_lists, lambda m: None
        h.tv = echo_tv.TV(self.ha, sleep=lambda s: None)
        h.lists = echo_lists.Lists(self.ha)
        self.rt = core.Router(Fake(), vc, h)

    def test_every_quick_button_phrase_routes_home(self):
        import re
        html = open(os.path.join(HERE, "index.html")).read()
        phrases = re.findall(r'data-say="([^"]+)"', html)
        self.assertGreaterEqual(len(phrases), 2)   # Shopping list and Movie mode; the TV buttons moved to the TV tab (no-home 2026-11-27)
        for ph in phrases:
            _, label = self.rt.handle(ph)
            self.assertTrue(label.startswith("home:") and label != "home:error", (ph, label))

    def test_tv_on_off_and_onn(self):
        self.assertEqual(self.rt.handle("turn on the TV")[1], "home:tv.power_on")
        self.assertIn(("remote", "turn_on", {"entity_id": "remote.living_room_tv"}), self.ha.calls)
        self.rt.handle("turn off the onn box")
        self.assertIn(("remote", "turn_off", {"entity_id": "remote.tv_box"}), self.ha.calls)

    def test_list_add_and_show(self):
        rep, lab = self.rt.handle("add milk to the shopping list")
        self.assertEqual(lab, "home:list.add")
        self.assertIn("milk", self.ha.todo)
        rep, lab = self.rt.handle("what is on the shopping list")
        self.assertIn("milk", rep)

    def test_scene(self):
        self.assertEqual(self.rt.handle("movie mode")[1], "home:scene.run")
        self.assertEqual(self.ha.calls, [])       # no light set up: said plainly, nothing called

    def test_ha_failure_is_a_sentence(self):
        def boom(*a, **k):
            raise RuntimeError("no HA_TOKEN")
        self.ha.service = boom
        rep, lab = self.rt.handle("turn on the TV")
        self.assertEqual(lab, "home:error")
        self.assertNotIn("HA_TOKEN", rep)

    def test_unrelated_text_unchanged(self):
        self.assertEqual(self.rt.handle("pause the music")[1], "music:pause")
        self.assertEqual(self.rt.handle("set a timer for five minutes")[1], "other")

    def test_no_home_means_old_behaviour(self):
        self.assertEqual(core.Router(Fake(), vc).handle("turn on the TV")[1], "other")

if __name__ == "__main__":
    unittest.main(verbosity=1)
