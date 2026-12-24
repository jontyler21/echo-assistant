#!/usr/bin/env python3
"""Echo Show 5 auto-dim: screen brightness follows the room light. Stdlib only, runs on the host.

One adb shell call per poll reads the ambient light sensor (m_alsps_input ABS_X, in lux, kept live
by WallPanel's SensorReader), the brightness setting, the brightness mode, the Echo's uptime and
whether WallPanel runs (~0.15 s round trip, ~60 ms of work on the Echo). Polls every 1 s while the
light is steady, every 0.35 s while a change is pending, every 0.33 s during a ramp. A second call
writes `settings put system screen_brightness N` only when the value changes. Nothing new runs on
the Echo.

Control law (pure, see Controller.step; tests in test_autodim.py):
  fast path (lights switched): median of the last 3 readings; when the light at least doubles or
    halves AND moves > 5 lux from the lux of the current target AND the brightness would change by
    more than max(6, 12 %), for 1.0 s (brighter) or 4.3 s (darker), a new target is taken at once.
  slow path (dusk, clouds): median over 15 s -> EMA (tau 20 s) of log10(lux+1); a new target when it
    moves > max(4 lux, 30 %) and the brightness band, for 5 s. 35 s after a fast step the reference
    lux is re-anchored to the settled slow value (one correction if the fast step was off).
  ramp: interpolated in log brightness, one write per 0.33 s: 10 -> 255 in 3.5 s, 255 -> 10 in 16 s,
    shorter changes proportionally (min 0.6 s). Steps stay under ~10 % going down.
  Simulated with the real poll timing: lights on 0 -> 20 lux: first step 2.0-3.1 s, at target 3.9-5.0 s;
  lights off 20 -> 0: first step 5.5-6.6 s, at the floor 14.1-15.2 s; 1 s flash and 4 s shadow: no
  change; 1 h of measured 200-lux noise (191-202): no change.
  No measurable screen-to-sensor feedback was found (205 lux at backlight 255, 204 at 1).
Other writers:
  255 written by HA's "Echo Show Boot Max Brightness" at the top of the hour, or any outside value
  within 10 min of an Echo boot -> put back at once (the poll runs every 1 s around hh:00).
  A value close to what autodim wants (e.g. HA's dark automation, 10) -> adopted.
  Any other outside value (voice "dim the screen" 40, "full brightness" 255) -> a manual override,
  held 30 min or until the room light changes by more than 4x.
Kill switch: env ECHO_AUTODIM=off|hold, or the file echo-ops/autodim.off ("hold" in it = keep the
current brightness, anything else = set 255 once). Undo everything: settings put system
screen_brightness 255; settings put system screen_brightness_mode 0.
"""
import json
import logging
import logging.handlers
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.environ.get("ECHO_AUTODIM_LOG", os.path.join(HERE, "autodim.log"))
STATE_PATH = os.environ.get("ECHO_AUTODIM_STATE", os.path.join(HERE, "autodim.state.json"))
OFF_FILE = os.environ.get("ECHO_AUTODIM_OFF_FILE", os.path.join(HERE, "autodim.off"))
IP_FILE = os.path.join(HERE, "echo.ip")

# (lux, brightness) points, interpolated in log10(lux + 1). Typical rooms:
# 0-2 lux dark, 8-22 lamps in the evening, 10-40 a dull day, 200-340 a sunny morning.
CURVE = [(0, 10), (2, 14), (5, 30), (10, 60), (20, 100), (40, 150), (80, 200), (150, 240), (250, 255)]
FLOOR = 10

IDLE_INTERVAL = 1.0     # s between polls while the light is steady
FAST_INTERVAL = 0.35    # s between polls while a change is pending, and around hh:00 (HA's hourly 255)
RAMP_TICK = 0.33        # s between polls+writes during a ramp
MEDIAN_N = 3            # median of the last 3 readings rejects a single-sample spike
SLOW_WINDOW = 15.0      # s, slow path: median of the readings in this window...
SLOW_TAU = 20.0         # s, ...then an EMA on log10(lux + 1) with this time constant
FAST_RATIO = 2.0        # fast path: the light must at least double or halve...
FAST_ABS = 5.0          # ...and move by more than this many lux
SLOW_DWELL = 5.0        # s the slow path's change must persist
DWELL_UP = 1.0          # s a brighter target must persist (a 1 s flash is ignored)
DWELL_DOWN = 4.3       # s a darker target must persist (a 4 s shadow is ignored)
RAMP_FULL_UP = 3.5      # s for a full 10 -> 255 ramp; shorter changes take less (log scale)
RAMP_FULL_DOWN = 16.0   # s for a full 255 -> 10 ramp (100 -> 10 takes ~11 s)
RAMP_MIN = 0.6          # s, shortest ramp
LUX_ABS = 4.0           # slow path: the lux must move by more than this...
LUX_REL = 0.30          # ...and more than this fraction (the sensor counts whole lux; near 0 the curve is steep)
OVERRIDE_HOLD = 1800.0  # s a manual brightness is respected
OVERRIDE_LUX_RATIO = 4.0
BOOT_GRACE = 600.0      # s after an Echo boot in which any outside value is put back
ADB_TIMEOUT = 4.0

READ_CMD = (
    'e=$(grep -l "^m_alsps_input$" /sys/class/input/event*/device/name 2>/dev/null|head -1);'
    'e=${e%/device/name};e=${e##*/};'
    'echo L=$(getevent -pl /dev/input/$e 2>/dev/null|grep -m1 ABS_X|sed "s/.*value \\([-0-9]*\\).*/\\1/");'
    'echo B=$(settings get system screen_brightness);'
    'echo M=$(settings get system screen_brightness_mode);'
    'echo U=$(cut -d" " -f1 /proc/uptime);'
    'echo W=$(pidof xyz.wallpanel.app)'
)


def curve(lux):
    """Brightness (int, FLOOR..255) for a lux reading."""
    x = math.log10(max(0.0, lux) + 1.0)
    pts = [(math.log10(l + 1.0), b) for l, b in CURVE]
    if x <= pts[0][0]:
        return max(FLOOR, pts[0][1])
    for (x0, b0), (x1, b1) in zip(pts, pts[1:]):
        if x <= x1:
            return max(FLOOR, int(round(b0 + (b1 - b0) * (x - x0) / (x1 - x0))))
    return pts[-1][1]


def band(b):
    """Hysteresis half-width around a brightness value."""
    return max(6, 0.12 * b)


def median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def parse_read(text):
    """Parse READ_CMD output -> dict or None when the essentials are missing."""
    d = {}
    for line in text.replace("\r", "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    try:
        return {
            "lux": float(d["L"]),
            "bright": int(d["B"]),
            "mode": int(d["M"]),
            "uptime": float(d["U"]),
            "wp": bool(d.get("W")),
        }
    except (KeyError, ValueError):
        return None


def near_top_of_hour(tm):
    """tm: time.struct_time. True from hh:59:57 to hh:00:30 (HA's hourly time_pattern fires at hh:00:00)."""
    return (tm.tm_min == 0 and tm.tm_sec <= 30) or (tm.tm_min == 59 and tm.tm_sec >= 57)


class Controller:
    """Pure control law. step() takes a reading and returns (write_value_or_None, [log messages]);
    next_interval() says when to poll again (fast while something is changing)."""

    def __init__(self):
        self.lux = deque(maxlen=MEDIAN_N)
        self.cur = None          # brightness we believe is set
        self.target = None       # committed target
        self.target_lux = None   # smoothed lux when the target was committed
        self.pending = None      # (value, since)
        self.ramp = None         # (start_value, start_time, duration)
        self.override_until = 0.0
        self.override_lux = None
        self.last_uptime = None
        self.status = "starting"
        self.med = None
        self.win = deque()       # (t, lux) for the slow path
        self.slow = None         # slow EMA of log10(lux + 1)
        self.slow_pending = None # (value, since)
        self.anchor_at = None    # when to re-anchor target_lux to the settled slow value
        self.last_t = None
        self.moving = False      # raw reading outside the gates: poll fast

    def _set_status(self, s, msgs):
        if s != self.status:
            msgs.append(s)
            self.status = s

    def next_interval(self):
        if self.ramp is not None and self.cur != self.target:
            return RAMP_TICK
        if (self.pending is not None or self.slow_pending is not None or self.moving
                or len(self.lux) < MEDIAN_N):
            return FAST_INTERVAL
        return IDLE_INTERVAL

    def _band_ok(self, want):
        return abs(want - self.target) > band(self.target)

    def _fast_gate(self, lux):
        """A big step: the light doubled/halved and moved > FAST_ABS lux since the last target."""
        L0 = self.target_lux
        return (abs(lux - L0) > FAST_ABS
                and ((lux + 1.0) / (L0 + 1.0) >= FAST_RATIO or (lux + 1.0) / (L0 + 1.0) <= 1 / FAST_RATIO))

    def _slow_gate(self, lux):
        L0 = self.target_lux
        return abs(lux - L0) > max(LUX_ABS, LUX_REL * L0)

    def _reset_slow(self, lux, now):
        """After a big step the slow path starts from the new level (old readings would pull it back)."""
        self.win.clear()
        self.win.append((now, lux))
        self.slow = math.log10(max(0.0, lux) + 1.0)
        self.slow_pending = None
        # target_lux came from a 3-sample median (noisy); once the slow value has settled at the new
        # level, measure later changes from it instead, without touching the brightness.
        self.anchor_at = now + SLOW_WINDOW + SLOW_TAU

    def _start_ramp(self, now):
        a, b = max(1, self.cur), max(1, self.target)
        full = RAMP_FULL_UP if b > a else RAMP_FULL_DOWN
        dur = max(RAMP_MIN, full * abs(math.log(b / a)) / math.log(255 / FLOOR))
        self.ramp = (a, now, dur)
        return dur

    def step(self, now, r, tm):
        """now: monotonic s; r: parse_read() dict or None (adb down); tm: local struct_time."""
        msgs = []
        if r is None:
            self._set_status("echo unreachable: holding", msgs)
            self.ramp = None
            return None, msgs
        if self.last_uptime is not None and r["uptime"] + 5 < self.last_uptime:
            msgs.append("echo rebooted (uptime %.0f s): state reset" % r["uptime"])
            self.lux.clear(); self.win.clear(); self.slow = None; self.pending = None
            self.slow_pending = None; self.override_until = 0.0
            self.ramp = None
        self.last_uptime = r["uptime"]
        if r["mode"] != 0:
            self._set_status("brightness mode is %d (automatic): hands off" % r["mode"], msgs)
            self.cur = None
            self.ramp = None
            return None, msgs
        if not r["wp"]:
            self._set_status("WallPanel not running (sensor may be stale): holding", msgs)
            self.ramp = None
            return None, msgs
        self.lux.append(r["lux"])
        med = median(self.lux)                    # fast path input (median of 3 rejects one spike)
        self.win.append((now, r["lux"]))
        while self.win and self.win[0][0] < now - SLOW_WINDOW:
            self.win.popleft()
        x = math.log10(max(0.0, median([l for _, l in self.win])) + 1.0)
        if self.slow is None:
            self.slow = x
        else:
            dt = max(0.0, now - (self.last_t if self.last_t is not None else now))
            self.slow += (1.0 - math.exp(-dt / SLOW_TAU)) * (x - self.slow)
        self.last_t = now
        slow = 10 ** self.slow - 1.0
        self.med = med
        want = curve(med)
        slow_want = curve(slow)

        if self.cur is None:                      # first reading: adopt what is set, ramp from there
            self.cur = r["bright"]
            self.ramp = None
            msgs.append("taking over at brightness %d (lux %.0f, wants %d)" % (self.cur, med, want))
        elif abs(r["bright"] - self.cur) > 1:     # somebody else wrote the setting
            ext = r["bright"]
            if (ext == 255 and near_top_of_hour(tm)) or r["uptime"] < BOOT_GRACE:
                msgs.append("outside value %d (HA hourly max-brightness or Echo boot): put back %d"
                            % (ext, self.cur))
                return self.cur, msgs
            self.ramp = None
            if abs(ext - want) <= band(want):
                msgs.append("outside value %d is close to the target %d: adopted" % (ext, want))
                self.cur = ext
                self.target = ext
                self.target_lux = med
                self.pending = None
                self._reset_slow(med, now)
                if self.override_until:
                    self.override_until = 0.0
                    msgs.append("manual hold ended (value back near the target)")
            else:
                msgs.append("manual brightness %d: held %d min or until the light changes %gx"
                            % (ext, OVERRIDE_HOLD // 60, OVERRIDE_LUX_RATIO))
                self.cur = ext
                self.target = ext
                self.pending = None
                self.override_until = now + OVERRIDE_HOLD
                self.override_lux = med
                self.status = "override"
                return None, msgs

        if self.override_until:
            ratio = (med + 1.0) / (self.override_lux + 1.0)
            big = abs(med - self.override_lux) > 10 and (ratio > OVERRIDE_LUX_RATIO or ratio < 1 / OVERRIDE_LUX_RATIO)
            if now < self.override_until and not big:
                return None, msgs
            msgs.append("manual hold ended (%s)" % ("light changed" if big else "time"))
            self.override_until = 0.0
            self.target = None

        new_target = False
        if self.target is None:
            if len(self.lux) >= MEDIAN_N:
                self.target = want
                self.target_lux = med
                self._reset_slow(med, now)
                new_target = True
            else:
                self._set_status("collecting", msgs)
                return None, msgs
        else:
            self.moving = self._fast_gate(r["lux"]) and self._band_ok(curve(r["lux"]))
            # fast path: a big step (lights switched), short dwell
            if self._fast_gate(med) and self._band_ok(want):
                up = want > self.target
                if self.pending is None or (self.pending[0] > self.target) != up:
                    self.pending = (want, now)
                else:
                    self.pending = (want, self.pending[1])
                if now - self.pending[1] >= (DWELL_UP if up else DWELL_DOWN) - 1e-6:
                    self.target, self.target_lux = want, med
                    self.pending = None
                    self._reset_slow(med, now)
                    new_target = True
            else:
                self.pending = None
            if (self.anchor_at is not None and now >= self.anchor_at and self.pending is None
                    and self.slow_pending is None):
                self.target_lux = slow
                self.anchor_at = None
                if self._band_ok(slow_want):          # the fast commit was off: one correction
                    self.target = slow_want
                    new_target = True
            # slow path: gradual drift (dusk, clouds), heavily smoothed
            if not new_target and self.pending is None:
                if self._slow_gate(slow) and self._band_ok(slow_want):
                    up = slow_want > self.target
                    if self.slow_pending is None or (self.slow_pending[0] > self.target) != up:
                        self.slow_pending = (slow_want, now)
                    else:
                        self.slow_pending = (slow_want, self.slow_pending[1])
                    if now - self.slow_pending[1] >= SLOW_DWELL - 1e-6:
                        self.target, self.target_lux = slow_want, slow
                        self.slow_pending = None
                        self.anchor_at = None
                        new_target = True
                else:
                    self.slow_pending = None

        self._set_status("running", msgs)
        if self.cur == self.target:
            self.ramp = None
            return None, msgs
        if new_target or self.ramp is None:
            dur = self._start_ramp(now)
            msgs.append("ramp %d -> %d over %.1f s (lux %.0f)" % (self.cur, self.target, dur, med))
        a, t0, dur = self.ramp
        f = min(1.0, (now - t0) / dur)
        new = int(round(math.exp(math.log(a) + f * (math.log(max(1, self.target)) - math.log(a)))))
        if f >= 1.0:
            new = self.target
        new = max(1, min(255, new))
        if new == self.cur:
            return None, msgs
        self.cur = new
        if new == self.target:
            self.ramp = None
        return new, msgs


# ---------------------------------------------------------------- runtime

class Runner:
    def __init__(self):
        self.stop = threading.Event()
        self.log = logging.getLogger("autodim")
        self.serial = None

    def echo_serial(self):
        try:
            ip = open(IP_FILE).read().strip()
        except OSError:
            ip = ""
        return ip + ":5555" if ip else os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555")

    def adb(self, cmd, timeout=ADB_TIMEOUT):
        """Run one adb shell command in a daemon thread; returns stdout or None. Never raises.
        The main thread only waits on an Event, so SIGTERM ends the wait at once (an earlier listener
        held shutdown 20 s on a blocking call); a hung adb client is killed, and the daemon thread
        cannot hold the process open."""
        if self.stop.is_set():
            return None
        box = {}
        done = threading.Event()

        def work():
            try:
                p = subprocess.Popen(["adb", "-s", self.serial, "shell", cmd],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL)
                box["p"] = p
                try:
                    out, _ = p.communicate(timeout=timeout)
                    if p.returncode == 0:
                        box["out"] = out.decode("utf-8", "replace")
                except subprocess.TimeoutExpired:
                    p.kill()
            except OSError:
                pass
            finally:
                done.set()

        threading.Thread(target=work, daemon=True).start()
        deadline = time.monotonic() + timeout + 1.0
        while not done.wait(0.1):
            if self.stop.is_set() or time.monotonic() > deadline:
                p = box.get("p")
                if p is not None and p.poll() is None:
                    try:
                        p.kill()
                    except OSError:
                        pass
                return None
        return None if self.stop.is_set() else box.get("out")

    def on_term(self, *_):
        self.stop.set()

    def kill_switch(self):
        v = os.environ.get("ECHO_AUTODIM", "").strip().lower()
        if v in ("off", "hold", "0", "false"):
            return "hold" if v == "hold" else "off"
        try:
            with open(OFF_FILE) as f:
                return "hold" if "hold" in f.read().lower() else "off"
        except OSError:
            return None

    def write_state(self, c, extra):
        st = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": c.status, "lux_median": c.med,
              "brightness": c.cur, "target": c.target}
        st.update(extra)
        tmp = STATE_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, STATE_PATH)
        except OSError:
            pass

    def run(self):
        signal.signal(signal.SIGTERM, self.on_term)
        signal.signal(signal.SIGINT, self.on_term)
        c = Controller()
        self.log.info("start (pid %d)", os.getpid())
        last_change = time.time()
        last_sample_log = 0.0
        last_state = 0.0
        killed_done = None
        while not self.stop.is_set():
            self.serial = self.echo_serial()
            now = time.monotonic()
            ks = self.kill_switch()
            if ks:
                if ks != killed_done:
                    self.log.info("kill switch: %s", ks)
                    if ks == "off":
                        if self.adb("settings put system screen_brightness 255") is not None:
                            self.log.info("set 255 (kill switch)")
                            killed_done = ks
                    else:
                        killed_done = ks
                    c = Controller()
                self.write_state(c, {"kill_switch": ks, "last_change": last_change})
                self.stop.wait(IDLE_INTERVAL)
                continue
            if killed_done:
                self.log.info("kill switch cleared: resuming")
                killed_done = None
            out = self.adb(READ_CMD)
            if self.stop.is_set():
                break
            r = parse_read(out) if out is not None else None
            write, msgs = c.step(now, r, time.localtime())
            for m in msgs:
                self.log.info(m)
            if write is not None and not self.stop.is_set():
                if self.adb("settings put system screen_brightness %d" % write) is not None:
                    if write == c.target or msgs:   # log ramp ends and reclaims, not every ramp step
                        self.log.info("brightness %d (lux med %.0f, raw %.0f, target %s)",
                                      write, c.med or 0, r["lux"], c.target)
                    last_change = time.time()
                else:
                    c.cur = None   # unknown now; re-adopt from the next reading
            wall = time.time()
            if r is not None and wall - last_sample_log >= 300:
                self.log.info("sample lux %.0f med %.0f brightness %d status %s",
                              r["lux"], c.med or 0, r["bright"], c.status)
                last_sample_log = wall
            if wall - last_state >= 30 or write is not None or msgs:
                self.write_state(c, {"last_change": last_change, "kill_switch": None,
                                     "adb": r is not None})
                last_state = wall
            nxt = c.next_interval() if r is not None else IDLE_INTERVAL * 2
            if near_top_of_hour(time.localtime(time.time() + nxt)) or near_top_of_hour(time.localtime()):
                nxt = min(nxt, FAST_INTERVAL)
            self.stop.wait(nxt)
        self.log.info("stop")


def setup_logging():
    lg = logging.getLogger("autodim")
    lg.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=256 * 1024, backupCount=2)
        fh.setFormatter(fmt)
        lg.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter("%(message)s"))
    lg.addHandler(sh)


if __name__ == "__main__":
    setup_logging()
    Runner().run()
