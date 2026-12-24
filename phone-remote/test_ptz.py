#!/usr/bin/env python3
"""Tests for the Reolink camera source: pan/tilt guard, the Home Assistant backend, the MJPEG reader and the /api/dog/ptz route.
No device, no Home Assistant, no network. Run: python3 test_ptz.py"""
import io
import json
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import phone_remote as pr  # noqa: E402
import pr_core as core  # noqa: E402


class Guard(unittest.TestCase):
    def setUp(self):
        self.t, self.sent = [100.0], []
        self.g = core.PtzGuard(self.sent.append, hold_s=0.9, clock=lambda: self.t[0], start_thread=False)

    def test_a_move_ends_by_itself_when_the_repeats_stop(self):
        self.g.move("left")
        self.assertEqual(self.sent, ["left"])
        self.t[0] += 0.5
        self.g.move("left")                       # the phone repeats: no second press, the time is extended
        self.assertEqual(self.sent, ["left"])
        self.t[0] += 0.8
        self.assertTrue(self.g.check())           # 0.8 s after the last repeat: still moving
        self.t[0] += 0.2
        self.assertFalse(self.g.check())          # past 0.9 s: the guard stops it
        self.assertEqual(self.sent, ["left", "stop"])
        self.assertFalse(self.g.check())
        self.assertEqual(self.sent, ["left", "stop"])

    def test_changing_direction_stops_first(self):
        self.g.move("left")
        self.g.move("up")
        self.assertEqual(self.sent, ["left", "stop", "up"])

    def test_explicit_stop_and_stop_when_idle(self):
        self.g.move("right")
        self.g.stop()
        self.assertEqual(self.sent, ["right", "stop"])
        self.assertFalse(self.g.check())
        self.g.stop()                              # always sends a stop: cheap and safe
        self.assertEqual(self.sent[-1], "stop")

    def test_a_failing_camera_never_raises(self):
        logs = []

        def boom(action):
            raise OSError("down")
        g = core.PtzGuard(boom, clock=lambda: self.t[0], log=logs.append, start_thread=False)
        g.move("left")
        g.stop()
        self.assertEqual(len(logs), 2)

    def test_the_watchdog_thread_stops_a_forgotten_move(self):
        import time
        sent = []
        g = core.PtzGuard(sent.append, hold_s=0.15)
        g.move("down")
        time.sleep(0.5)
        self.assertEqual(sent, ["down", "stop"])


class Joystick(unittest.TestCase):
    """The vector form: dead zone, speed from the deflection, diagonals as alternating pan and tilt pulses."""

    def setUp(self):
        self.t, self.sent = [100.0], []
        self.g = core.PtzGuard(lambda *a: self.sent.append(a), hold_s=0.9, clock=lambda: self.t[0], start_thread=False, pulse_s=0.2)

    def test_dead_zone(self):
        for x, y in ((0, 0), (0.1, 0.1), (0.19, 0), (0, -0.14), (0.14, 0.14)):
            self.assertIsNone(core.ptz_plan(x, y), (x, y))
        self.assertIsNotNone(core.ptz_plan(0.2, 0))
        self.assertEqual(self.g.vector(0.1, 0.05), (0, []))
        self.assertEqual(self.sent, [("stop",)])          # a stick back in the middle stops the camera

    def test_speed_scales_with_deflection(self):
        speeds = [core.ptz_plan(m, 0)[0] for m in (0.2, 0.4, 0.6, 0.8, 1.0)]
        self.assertEqual(speeds[0], core.PTZ_SPEED_SLOW)
        self.assertEqual(speeds[-1], core.PTZ_SPEED_FAST)
        self.assertEqual(speeds, sorted(speeds))
        self.assertEqual(len(set(speeds)), 5)
        self.assertEqual(core.ptz_plan(5, 0), core.ptz_plan(1, 0))          # clamped
        self.assertEqual(core.ptz_plan(0.8, 0.8)[0], core.PTZ_SPEED_FAST)   # magnitude capped at 1
        self.assertTrue(all(1 <= s <= 64 for s in speeds))

    def test_directions_screen_coordinates(self):
        self.assertEqual(core.ptz_plan(1, 0)[1], [("right", 1.0)])
        self.assertEqual(core.ptz_plan(-1, 0)[1], [("left", 1.0)])
        self.assertEqual(core.ptz_plan(0, 1)[1], [("down", 1.0)])
        self.assertEqual(core.ptz_plan(0, -1)[1], [("up", 1.0)])
        self.assertEqual(core.ptz_plan(1, 0.3)[1], [("right", 1.0)])      # under 22.5 deg off the axis: pure pan

    def test_diagonal_split(self):
        speed, axes = core.ptz_plan(0.6, -0.3)
        self.assertEqual([d for d, _ in axes], ["right", "up"])
        self.assertAlmostEqual(axes[0][1], 2 / 3)
        self.assertAlmostEqual(axes[1][1], 1 / 3)
        self.assertEqual([d for d, _ in core.ptz_plan(-0.5, 0.5)[1]], ["left", "down"])

    def test_diagonal_alternates_in_proportion(self):
        dirs = []
        for _ in range(30):
            self.g.vector(0.8, 0.4)          # the phone repeats; every pulse slot goes to the axis owed the most time
            dirs.append(self.g.dir)
            self.t[0] += 0.2
            self.g.check()
        self.assertEqual((dirs.count("right"), dirs.count("down")), (20, 10))
        self.assertTrue(all(len(a) == 2 and a[1] == core.ptz_plan(0.8, 0.4)[0] for a in self.sent))
        self.assertNotIn(("stop",), self.sent)

    def test_straight_move_presses_once_and_resends_only_on_change(self):
        self.g.vector(1, 0)
        self.t[0] += 0.3
        self.g.vector(1, 0)
        self.assertEqual(self.sent, [("right", core.PTZ_SPEED_FAST)])
        self.g.vector(0.5, 0)
        self.g.vector(0, 0.5)
        self.assertEqual([a[0] for a in self.sent], ["right", "right", "down"])

    def test_no_move_speed_means_one_press_per_direction(self):
        presses = []
        g = core.PtzGuard(lambda a, *sp: presses.append((a,) + sp), 0.7, start_thread=False, speed_used=lambda: False)
        for x in (0.4, 0.55, 0.7, 0.95, 0.5):        # the finger changes how hard it pushes, not where
            g.vector(x, 0.0)
        self.assertEqual(len(presses), 1)
        g.vector(-0.6, 0.0)                          # a new direction still sends
        self.assertEqual(len(presses), 2)
        g.stop()
        self.assertEqual(presses[-1], ("stop",))

    def test_pushes_that_arrive_during_a_slow_press_collapse_to_the_newest(self):
        import threading
        import time
        presses, gate, started = [], threading.Event(), threading.Event()

        def press(a, *sp):
            presses.append(a)
            if a == "right":
                started.set()
                gate.wait(2)                     # a slow camera call
        g = core.PtzGuard(press, 5.0, start_thread=False, speed_used=lambda: False)
        t = threading.Thread(target=lambda: g.vector(1.0, 0.0))
        t.start()
        self.assertTrue(started.wait(2))
        for v in ((0.0, 1.0), (-1.0, 0.0), (0.0, -1.0)):      # three newer pushes while the first press is in flight
            g.vector(*v)
        gate.set()
        t.join(2)
        self.assertEqual(presses, ["right", "up"])               # only the newest one ran, the two stale ones were dropped

    def test_stop_cancels_a_queued_push(self):
        g = core.PtzGuard(lambda a, *sp: None, 5.0, start_thread=False, speed_used=lambda: False)
        g.latest = (1.0, 0.0)
        g.stop()
        self.assertIsNone(g.latest)

    def test_with_move_speed_a_new_deflection_still_sends(self):
        presses = []
        g = core.PtzGuard(lambda a, *sp: presses.append((a,) + sp), 0.7, start_thread=False, speed_used=lambda: True)
        g.vector(0.4, 0.0)
        g.vector(0.95, 0.0)
        self.assertEqual(len(presses), 2)

    def test_auto_stop_when_the_phone_goes_silent(self):
        self.g.vector(0.7, 0.7)
        self.t[0] += 0.5
        self.assertTrue(self.g.check())
        self.t[0] += 0.5
        self.assertFalse(self.g.check())
        self.assertEqual(self.sent[-1], ("stop",))
        self.assertFalse(self.g.check())

    def test_the_watchdog_thread_stops_a_forgotten_joystick_move(self):
        import time
        sent = []
        g = core.PtzGuard(lambda *a: sent.append(a), hold_s=0.15)
        g.vector(0.9, 0.9)
        time.sleep(0.6)
        self.assertEqual(sent[-1], ("stop",))
        self.assertIsNone(g.dir)

    def test_old_direction_after_joystick(self):
        self.g.vector(1, 0)
        self.g.move("right")                 # the old form after a joystick move: a plain button press
        self.assertEqual(self.sent[-2:], [("stop",), ("right",)])


class FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Backend(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.reply = {}

        def ha(path, data=None, timeout=15):
            self.calls.append((path, data))
            return self.reply.get(path, FakeResp(b"{}"))
        self.old = pr.ReolinkBackends._ha
        pr.ReolinkBackends._ha = staticmethod(ha)
        self.addCleanup(lambda: setattr(pr.ReolinkBackends, "_ha", self.old))
        self.b = pr.ReolinkBackends()

    def test_nothing_to_start_or_stop(self):
        self.assertEqual((self.b.camera_start(), self.b.camera_stop(), self.b.camera_off()), (True, True, True))
        self.assertTrue(self.b.ptz_supported)
        self.assertFalse(pr.Backends.ptz_supported)

    def test_pan_presses_the_home_assistant_button(self):
        self.b.ptz("left")
        self.b.ptz("stop")
        self.assertEqual(self.calls[0], ("/api/services/button/press", {"entity_id": "button.camera_1_ptz_left"}))
        self.assertEqual(self.calls[1][1]["entity_id"], "button.camera_1_ptz_stop")
        with self.assertRaises(ValueError):
            self.b.ptz("zoom")

    def test_joystick_uses_reolink_ptz_move_with_a_speed(self):
        self.b.ptz("left", 20)
        self.assertEqual(self.calls[-1], ("/api/services/reolink/ptz_move",
                                          {"entity_id": "button.camera_1_ptz_left", "speed": 20}))
        self.b.ptz("stop", 20)                # stop is always the stop button
        self.assertEqual(self.calls[-1], ("/api/services/button/press", {"entity_id": "button.camera_1_ptz_stop"}))
        n = len(self.calls)
        for bad in (0, 65, 2.5, True, "9"):
            with self.assertRaises(ValueError):
                self.b.ptz("up", bad)
        self.assertEqual(len(self.calls), n)

    def test_a_camera_without_move_speed_falls_back_to_the_plain_button(self):
        import urllib.error
        self.addCleanup(lambda: setattr(pr.ReolinkBackends, "ptz_speed_ok", True))
        pr.ReolinkBackends.ptz_speed_ok = True
        real = pr.ReolinkBackends._ha

        def ha(path, data=None, timeout=15):
            self.calls.append((path, data))
            if path == "/api/services/reolink/ptz_move":
                raise urllib.error.HTTPError(path, 400, "does not support action reolink.ptz_move", {}, io.BytesIO(b"{}"))
            return FakeResp(b"{}")
        pr.ReolinkBackends._ha = staticmethod(ha)
        self.b.ptz("right", 20)
        self.assertEqual(self.calls[-1], ("/api/services/button/press", {"entity_id": "button.camera_1_ptz_right"}))
        self.assertFalse(pr.ReolinkBackends.ptz_speed_ok)
        n = len(self.calls)
        self.b.ptz("left", 30)                # remembered: no second try of ptz_move
        self.assertEqual(len(self.calls), n + 1)
        self.assertEqual(self.calls[-1][0], "/api/services/button/press")
        with self.assertRaises(ValueError):
            self.b.ptz("up", 0)               # a bad speed is still refused

    def test_presets_and_goto(self):
        self.reply["/api/states/select.camera_1_ptz_preset"] = FakeResp(json.dumps({"attributes": {"options": ["1", "Couch"]}}).encode())
        self.assertEqual(self.b.ptz_presets(), ["1", "Couch"])
        self.b.ptz_goto("Couch")
        self.assertEqual(self.calls[-1], ("/api/services/select/select_option",
                                          {"entity_id": "select.camera_1_ptz_preset", "option": "Couch"}))

    def test_a_still_must_be_a_jpeg(self):
        self.reply["/api/camera_proxy/camera.living_room_clear"] = FakeResp(b"\xff\xd8\xff\xdbDATA")
        self.assertEqual(self.b.camera_frame(), b"\xff\xd8\xff\xdbDATA")
        self.reply["/api/camera_proxy/camera.living_room_clear"] = FakeResp(b"<html>")
        with self.assertRaises(ValueError):
            self.b.camera_frame()

    def test_the_mjpeg_stream_is_split_into_frames(self):
        def part(body):
            return b"--frameboundary\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(body) + body + b"\r\n"
        self.reply["/api/camera_proxy_stream/camera.living_room_clear"] = FakeResp(part(b"\xff\xd8one") + part(b"\xff\xd8two!") + b"--frameboundary\r\n")
        self.assertEqual(list(self.b.camera_frames()), [b"\xff\xd8one", b"\xff\xd8two!"])


class Night(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.state = {"state": "auto", "attributes": {"options": ["auto", "color", "blackwhite"]}}

        def ha(path, data=None, timeout=15):
            self.calls.append((path, data))
            return FakeResp(json.dumps(self.state).encode())
        self.old = pr.ReolinkBackends._ha
        pr.ReolinkBackends._ha = staticmethod(ha)
        self.addCleanup(lambda: setattr(pr.ReolinkBackends, "_ha", self.old))
        self.b = pr.ReolinkBackends()

    def test_read_and_set(self):
        self.assertEqual(self.b.night_get(), {"mode": "auto", "options": ["auto", "color", "blackwhite"]})
        self.b.night_set("blackwhite")
        self.assertEqual(self.calls[-1], ("/api/services/select/select_option",
                                          {"entity_id": "select.camera_1_day_night_mode", "option": "blackwhite"}))
        with self.assertRaises(ValueError):
            self.b.night_set("disco")

    def test_only_the_reolink_source_has_it(self):
        self.assertTrue(self.b.night_supported)
        self.assertFalse(pr.Backends.night_supported)


class Route(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.g = core.CameraGrants(ttl=90, clock=lambda: self.t[0])
        self.tok = self.g.issue("c1")
        self.sent, self.denied, self.out = [], None, None
        guard = core.PtzGuard(self.sent.append, clock=lambda: self.t[0], start_thread=False)
        self.goto = []
        outer = self

        class B:
            ptz_supported = True

            def ptz_goto(self, name):
                outer.goto.append(name)

            def ptz_presets(self):
                return ["1"]
        h = types.SimpleNamespace()
        h.app = types.SimpleNamespace(cam=self.g, ptz=guard, b=B(), rl=core.RateLimiter(clock=lambda: self.t[0]))
        h.headers = {core.CAMERA_HEADER: self.tok}
        h.client, h.user = (lambda: "c1"), (lambda: "u")
        h.deny = lambda code, why: setattr(self, "denied", (code, why))
        h.send = lambda code, body=b"", *a, **k: setattr(self, "out", (code, body))
        self.body = {}
        h.json_body = lambda: self.body
        self.h = h

    def call(self, body):
        self.body, self.denied, self.out = body, None, None
        pr.Handler.ptz_move(self.h)

    def test_move_and_stop(self):
        self.call({"dir": "right"})
        self.call({"dir": "stop"})
        self.assertEqual((self.sent, self.out[0]), (["right", "stop"], 200))

    def test_needs_a_live_grant_from_this_client(self):
        self.h.headers = {}
        self.call({"dir": "left"})
        self.assertEqual((self.denied, self.sent), ((403, "camera not confirmed"), []))
        self.h.headers = {core.CAMERA_HEADER: self.tok}
        self.g.revoke(self.tok, "c1")
        self.call({"dir": "left"})
        self.assertEqual(self.denied[0], 403)

    def test_bad_input_and_no_pan_tilt(self):
        self.call({"dir": "sideways"})
        self.assertEqual(self.denied, (400, "bad direction"))
        self.h.app.ptz = None
        self.call({"dir": "left"})
        self.assertEqual(self.denied, (404, "no pan and tilt"))

    def test_old_body_still_presses_plain_buttons(self):
        self.call({"dir": "up"})
        self.call({"dir": "up"})
        self.t[0] += 1.0
        self.h.app.ptz.check()                # the phone went silent: auto-stop
        self.assertEqual((self.sent, self.out), (["up", "stop"], (200, {"ok": True})))

    def test_joystick_vector(self):
        sent = []
        self.h.app.ptz = core.PtzGuard(lambda *a: sent.append(a), clock=lambda: self.t[0], start_thread=False)
        self.call({"x": 1, "y": 0})
        self.assertEqual(self.out, (200, {"ok": True, "speed": core.PTZ_SPEED_FAST, "dirs": ["right"]}))
        self.call({"x": 3.5, "y": -0.2})      # clamped to 1
        self.assertEqual(self.out[1]["speed"], core.PTZ_SPEED_FAST)
        self.call({"x": 0.5, "y": 0.5})
        self.assertEqual(self.out[1]["dirs"], ["right", "down"])
        self.call({"x": 0.05, "y": -0.1})     # dead zone
        self.assertEqual(self.out, (200, {"ok": True, "speed": 0, "dirs": []}))
        self.assertEqual(sent[-1], ("stop",))
        self.call({"y": -0.9})                # a missing axis is 0
        self.assertEqual(self.out[1]["dirs"], ["up"])

    def test_joystick_bad_input(self):
        sent = []
        self.h.app.ptz = core.PtzGuard(lambda *a: sent.append(a), clock=lambda: self.t[0], start_thread=False)
        for bad in ({"x": "1", "y": 0}, {"x": float("nan"), "y": 0}, {"x": 0, "y": float("inf")}, {"x": True, "y": 0},
                    {"x": None}, {"x": [1]}, {"x": 10 ** 400, "y": 0}, {"x": 0.5, "y": {"a": 1}}):
            self.call(bad)
            self.assertEqual(self.denied, (400, "bad vector"), bad)
        self.assertEqual(sent, [])

    def test_joystick_needs_a_grant(self):
        self.h.headers = {}
        self.call({"x": 1, "y": 0})
        self.assertEqual((self.denied, self.sent), ((403, "camera not confirmed"), []))

    def test_presets(self):
        self.call({"preset": "Couch"})
        self.assertEqual((self.goto, self.out[0]), (["Couch"], 200))

    def test_rate_limit(self):
        for _ in range(30):
            self.call({"dir": "left"})
        self.call({"dir": "left"})
        self.assertEqual(self.denied, (429, "slow down"))

    def night(self, body):
        self.body, self.denied, self.out = body, None, None
        pr.Handler.night_post(self.h)

    def test_night_vision_needs_a_grant_and_a_known_mode(self):
        modes = []
        self.h.app.b.night_supported = True

        def night_set(m):
            if m not in ("auto", "color", "blackwhite"):
                raise ValueError(m)
            modes.append(m)
        self.h.app.b.night_set = night_set
        self.night({"mode": "blackwhite"})
        self.assertEqual((modes, self.out[0]), (["blackwhite"], 200))
        self.night({"mode": "disco"})
        self.assertEqual(self.denied, (400, "unknown mode"))
        self.night({"mode": 5})
        self.assertEqual(self.denied, (400, "bad body"))
        self.h.headers = {}
        self.night({"mode": "auto"})
        self.assertEqual(self.denied, (403, "camera not confirmed"))
        self.assertEqual(modes, ["blackwhite"])

    def test_night_vision_is_404_without_the_reolink_source(self):
        self.night({"mode": "auto"})
        self.assertEqual(self.denied, (404, "no night vision switch"))

    def test_app_has_no_guard_without_pan_tilt(self):
        a = pr.App(pr.StubBackends(), "t" * 43)
        self.assertIsNone(a.ptz)
        b = pr.StubBackends()
        b.ptz_supported = True
        b.ptz = lambda act: None
        self.assertIsNotNone(pr.App(b, "t" * 43).ptz)

    def test_app_guard_passes_the_speed_only_for_the_joystick(self):
        calls = []
        b = pr.StubBackends()
        b.ptz_supported = True
        b.ptz = lambda *a: calls.append(a)
        g = pr.App(b, "t" * 43).ptz
        g.move("left")
        g.vector(0, -1)
        g.stop()
        self.assertEqual(calls, [("left",), ("up", core.PTZ_SPEED_FAST), ("stop",)])   # a new direction replaces the old one


if __name__ == "__main__":
    unittest.main()
