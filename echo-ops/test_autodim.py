#!/usr/bin/env python3
"""Offline tests for autodim.py's control law (no adb, no Echo). Run: python3 -E -s test_autodim.py"""
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autodim as ad  # noqa: E402

NOON = time.struct_time((2026, 11, 25, 12, 30, 0, 2, 329, 0))
TOP = time.struct_time((2026, 11, 25, 13, 0, 2, 2, 329, 0))


def reading(lux, bright, mode=0, uptime=50000.0, wp=True):
    return {"lux": float(lux), "bright": bright, "mode": mode, "uptime": uptime, "wp": wp}


class Sim:
    """Drive a Controller like the runtime does: the setting follows every write."""

    def __init__(self, bright=255, uptime=50000.0):
        self.c = ad.Controller()
        self.t = 0.0
        self.bright = bright
        self.uptime = uptime
        self.writes = []

    LAT = 0.15   # adb round trip, measured

    def tick(self, lux, tm=NOON, dt=None, **kw):
        w, msgs = self.c.step(self.t, reading(lux, self.bright, uptime=self.uptime, **kw), tm)
        if w is not None:
            self.writes.append((self.t, w))
            self.bright = w
        if dt is None:
            dt = self.c.next_interval() + self.LAT
        self.t += dt
        self.uptime += dt
        return w, msgs

    def run(self, lux_fn, seconds, **kw):
        end = self.t + seconds
        while self.t < end:
            self.tick(lux_fn(self.t) if callable(lux_fn) else lux_fn, **kw)


def sweep(a, b, start):
    """Light steady at a, then b at a time swept over 17 poll phases. Returns the worst seconds to
    the first write, the worst seconds to reach the target band, and the writes of phase 0."""
    F, R, W = [], [], None
    for i in range(17):
        s = Sim(bright=start)
        s.run(a, 60)
        T = s.t + i * 0.1
        n = len(s.writes)
        s.run(lambda t: a if t < T else b, 45)
        w = s.writes[n:]
        g = ad.curve(b)
        F.append(w[0][0] - T)
        R.append(next(t for t, v in w if abs(v - g) <= ad.band(g)) - T)
        W = W or w
    return max(F), max(R), W


class Curve(unittest.TestCase):
    def test_monotone_and_bounded(self):
        prev = 0
        for lux in range(0, 2000):
            b = ad.curve(lux)
            self.assertGreaterEqual(b, prev)
            self.assertTrue(ad.FLOOR <= b <= 255)
            prev = b

    def test_anchor_points(self):
        self.assertEqual(ad.curve(0), 10)
        self.assertEqual(ad.curve(-3), 10)
        self.assertEqual(ad.curve(20), 100)
        self.assertEqual(ad.curve(5000), 255)

    def test_parse(self):
        r = ad.parse_read("L=204\r\nB=255\r\nM=0\r\nU=8715.74\r\nW=1223\r\n")
        self.assertEqual(r, {"lux": 204.0, "bright": 255, "mode": 0, "uptime": 8715.74, "wp": True})
        self.assertFalse(ad.parse_read("L=1\nB=3\nM=0\nU=1\nW=\n")["wp"])
        self.assertIsNone(ad.parse_read("L=\nB=255\nM=0\nU=1\nW=1\n"))
        self.assertIsNone(ad.parse_read("error: device offline"))


class Law(unittest.TestCase):
    def test_settles_and_never_hunts_on_noise(self):
        rnd = random.Random(1)
        for base in (0, 1, 3, 8, 20, 60, 200, 300):
            s = Sim()
            if base > 5:
                fn = lambda t: max(0, base + rnd.randint(-3, 3))
            else:
                fn = lambda t: rnd.choice([max(0, base - 1), base, base + 1])
            s.run(fn, 1800)
            settled = [w for t, w in s.writes if t > 120]
            self.assertEqual(settled, [], "base %d hunted: %s" % (base, settled))
            self.assertLessEqual(abs(s.bright - ad.curve(base)), ad.band(ad.curve(base)) + 1, base)

    def test_steady_200_lux_real_noise_zero_changes(self):
        # measured 2026-11-25: 191-202 lux over 8 min at ~200 lux
        rnd = random.Random(3)
        s = Sim(bright=ad.curve(200))
        s.run(lambda t: rnd.randint(191, 202), 3600)
        self.assertEqual(s.writes, [])

    def test_lights_on_fast(self):
        first, reach = sweep(0, 20, 10)[:2]
        self.assertLessEqual(first, 3.2)
        self.assertLessEqual(reach, 5.2)

    def test_lights_off_glide(self):
        first, reach, w = sweep(20, 0, 100)
        self.assertLessEqual(first, 7.0)
        self.assertLessEqual(reach, 16.0)
        ramp = w[-1][0] - w[0][0]
        self.assertTrue(8.0 <= ramp <= 15.0, ramp)
        vals = [100] + [v for _, v in w]
        for x, y in zip(vals, vals[1:]):     # small steps: never more than 12 % or 2 units at a time
            self.assertLessEqual(x - y, max(2, 0.12 * x), vals)

    def test_brief_flash_and_shadow_ignored(self):
        for i in range(17):
            phase = i * 0.1
            s = Sim(bright=100)
            s.run(20, 30)
            n = len(s.writes)
            t0 = s.t + phase
            s.run(lambda t: 400 if t0 <= t < t0 + 1.0 else 20, 30)     # 1 s phone torch
            self.assertEqual(len(s.writes), n, "flash, phase %s" % phase)
            t1 = s.t + phase
            s.run(lambda t: 0 if t1 <= t < t1 + 4.0 else 20, 30)       # 4 s hand over the sensor
            self.assertEqual(len(s.writes), n, "shadow, phase %s" % phase)

    def test_slow_dusk_is_monotone(self):
        s = Sim(bright=255)
        rnd = random.Random(2)
        s.run(lambda t: round(max(0.0, 300 * (1 - t / 5400.0) + rnd.uniform(-2, 2))), 5400 + 600)
        self.assertLessEqual(s.bright, ad.FLOOR + 6)
        down = all(b <= a for (_, a), (_, b) in zip(s.writes, s.writes[1:]))
        self.assertTrue(down, "brightness went back up during a monotone dusk")

    def test_polls_slow_when_steady(self):
        s = Sim(bright=ad.curve(20))
        s.run(20, 60)
        self.assertEqual(s.c.next_interval(), ad.IDLE_INTERVAL)


class OtherWriters(unittest.TestCase):
    def test_hourly_ha_255_is_put_back_at_once(self):
        s = Sim(bright=255)
        s.run(0, 400)
        self.assertEqual(s.bright, 10)
        s.bright = 255                       # HA writes 255 at hh:00:00
        w, msgs = s.tick(0, tm=TOP, dt=1.0)
        self.assertEqual(w, 10)
        self.assertIn("put back", msgs[0])

    def test_255_mid_hour_is_a_manual_override(self):
        s = Sim(bright=255)
        s.run(0, 400)
        s.bright = 255                       # voice "full brightness"
        w, msgs = s.tick(0)
        self.assertIsNone(w)
        self.assertIn("manual", msgs[0])
        s.run(0, ad.OVERRIDE_HOLD - 30)
        self.assertEqual(s.bright, 255)
        s.run(0, 400)
        self.assertEqual(s.bright, 10)

    def test_override_ends_when_light_changes_a_lot(self):
        s = Sim(bright=100)
        s.run(20, 120)
        s.bright = 40                        # voice "dim the screen"
        s.tick(20)
        s.run(20, 300)
        self.assertEqual(s.bright, 40)
        s.run(300, 200)                      # sun comes out
        self.assertGreater(s.bright, 200)

    def test_value_close_to_target_is_adopted(self):
        s = Sim(bright=255)
        s.run(0, 400)
        s.bright = 12                        # HA dark automation writes 10ish
        w, msgs = s.tick(0)
        self.assertIn("adopted", msgs[0])
        self.assertEqual(s.c.override_until, 0.0)

    def test_manual_then_back_near_target_ends_hold(self):
        s = Sim(bright=255)
        s.run(200, 120)
        s.bright = 40
        s.tick(200)
        self.assertGreater(s.c.override_until, 0)
        s.bright = ad.curve(200) - 1
        s.tick(200)
        self.assertEqual(s.c.override_until, 0.0)
        s.run(30, 200)                       # and it follows the light again
        self.assertLess(s.bright, 200)

    def test_reboot_reclaims_any_value(self):
        s = Sim(bright=255)
        s.run(0, 400)
        s.uptime = 30.0                      # Echo rebooted
        s.bright = 102
        w, msgs = s.tick(0)
        self.assertTrue(any("rebooted" in m for m in msgs))
        self.assertEqual(w, 10)

    def test_adb_down_holds_quietly(self):
        c = ad.Controller()
        w, msgs = c.step(0, None, NOON)
        self.assertIsNone(w)
        self.assertEqual(len(msgs), 1)
        w, msgs = c.step(5, None, NOON)
        self.assertEqual(msgs, [])          # logged once, not every cycle

    def test_auto_mode_and_no_wallpanel_hands_off(self):
        c = ad.Controller()
        self.assertIsNone(c.step(0, reading(0, 255, mode=1), NOON)[0])
        self.assertIsNone(c.step(5, reading(0, 255, wp=False), NOON)[0])

    def test_top_of_hour_window(self):
        mk = lambda m, s: time.struct_time((2026, 1, 1, 3, m, s, 0, 1, 0))
        self.assertTrue(ad.near_top_of_hour(mk(0, 0)))
        self.assertTrue(ad.near_top_of_hour(mk(59, 58)))
        self.assertFalse(ad.near_top_of_hour(mk(0, 45)))
        self.assertFalse(ad.near_top_of_hour(mk(30, 0)))


class Runtime(unittest.TestCase):
    def test_sigterm_stops_within_2s_even_during_a_hung_adb(self):
        d = tempfile.mkdtemp()
        fake = os.path.join(d, "adb")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nsleep 30\n")
        os.chmod(fake, 0o755)
        env = dict(os.environ, PATH=d + ":" + os.environ["PATH"],
                   ECHO_AUTODIM_LOG=os.path.join(d, "l"), ECHO_AUTODIM_STATE=os.path.join(d, "s"),
                   ECHO_AUTODIM_OFF_FILE=os.path.join(d, "none"))
        p = subprocess.Popen([sys.executable, "-E", "-s", ad.__file__], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        t = time.monotonic()
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=5)
        self.assertLess(time.monotonic() - t, 2.0)

    def test_kill_switch_file(self):
        d = tempfile.mkdtemp()
        off = os.path.join(d, "off")
        r = ad.Runner()
        old = ad.OFF_FILE
        try:
            ad.OFF_FILE = off
            os.environ.pop("ECHO_AUTODIM", None)
            self.assertIsNone(r.kill_switch())
            open(off, "w").write("hold\n")
            self.assertEqual(r.kill_switch(), "hold")
            open(off, "w").write("")
            self.assertEqual(r.kill_switch(), "off")
            os.environ["ECHO_AUTODIM"] = "off"
            os.remove(off)
            self.assertEqual(r.kill_switch(), "off")
        finally:
            ad.OFF_FILE = old
            os.environ.pop("ECHO_AUTODIM", None)


if __name__ == "__main__":
    unittest.main(verbosity=1)
