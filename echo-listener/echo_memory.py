"""Foreground-first memory and CPU steward for the Echo Show 5 (1 GB RAM, 4x A53 at 1.3 GHz).

Goal: the app on screen (for example Spotify playing a video episode) must not be choked by
background work. Measured on 2026-11-21: with Spotify in front, WallPanel's camera pipeline
(motion + face + QR detection at 10 fps, and its garbage collector) burned 54-82 % of a core and
camerahalserver another 14-18 %. The CPU was 3-12 % idle while a video episode started, and the
first video frame came 28-34 s after opening the episode.

What it does (each action is one adb round trip, run in a background thread):

  slim    when an app other than WallPanel is in front:
          - moves every thread of WallPanel and of its WebView renderer into the `background`
            cpuset (CPU 0 only) and stune group, and renices them to ECHO_MEM_NICE (10).
            WallPanel keeps running: MQTT, voice replies, camera and motion all still work,
            just with less CPU;
          - `am kill-all` (Android kills only cached, safe-to-kill background processes; it
            never touches WallPanel, HA Companion, system UI or the voice path), at most once
            per ECHO_MEM_KILL_COOLDOWN;
          - `am send-trim-memory xyz.wallpanel.app MODERATE` (the WebView drops its caches);
          - optional (ECHO_MEM_BLANK=1, off by default): loads about:blank in WallPanel and
            reloads the dashboard on unslim. It frees about 50 MB, but the voice overlay that
            media_duck raises on wake would then show a blank page or a reload.
  unslim  when WallPanel is back in front (or on wake, or on "go home"): puts the threads back
          in the `foreground` cpuset and stune group, restores each thread's recorded original
          nice (kept in /data/local/tmp/echo_mem_nice.txt on the Echo), and reloads the page if
          it was blanked.
  guard   if MemAvailable stays below ECHO_MEM_LOW_KB while another app is in front, runs the
          same safe trims, at most once per ECHO_MEM_KILL_COOLDOWN.
  dedupe  on "go home", if WallPanel has more than one dashboard activity stacked (each plain
          `am start -n ...BrowserActivityNative` adds one, and each runs its own copy of
          dashboard.html), relaunches it once with NEW_TASK|CLEAR_TASK, so exactly one is left.
  watch   logs a one-line memory summary every ECHO_MEM_LOG_EVERY seconds, and logs any kill
          or death of the foreground app, Spotify or WallPanel (from the events log).

Fail-safe: before changing anything it writes the state file (ECHO_MEM_STATE). On start, or
after a crash, the next Steward undoes whatever the file says. Nothing it does survives a
reboot or a WallPanel restart (a new process starts with normal priority).

Cost: no polling faster than ECHO_MEM_INTERVAL (default 45 s, one adb call of about 0.3 s on the
Echo), plus one call per event (open Spotify, go home, wake, reply done).

Settings (environment):
  ECHO_MEM=1                 0 turns the module into a no-op
  ECHO_MEM_INTERVAL=45       seconds between background checks (0 = only on events)
  ECHO_MEM_LOG_EVERY=600     seconds between summary lines
  ECHO_MEM_NICE=10           nice level for WallPanel threads while slimmed
  ECHO_MEM_LOW_KB=120000     MemAvailable guard threshold (idle with Spotify alive: 140-220 MB)
  ECHO_MEM_KILL_CACHED=1     allow `am kill-all` (cached processes only)
  ECHO_MEM_KILL_COOLDOWN=300 seconds between kill-all/trim rounds
  ECHO_MEM_BLANK=0           1 = blank the dashboard while another app is in front
  ECHO_MEM_STATE=~/.cache/echo-listener/echo_memory_state.json
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

DEFAULT_SERIAL = os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555")
WALLPANEL_PKG = "xyz.wallpanel.app"
WALLPANEL = WALLPANEL_PKG + "/.ui.activities.BrowserActivityNative"
WATCH_PKGS = ("com.spotify.music", WALLPANEL_PKG)
MARK = "@@MEM@@"


def _env(name, default, cast=int):
    try:
        return cast(os.environ.get(name, default))
    except (TypeError, ValueError):
        return cast(default)


# One round trip: front activity, meminfo, WallPanel pids, dashboard instance count, recent kills.
# The renderer is the isolated WebView process whose ProcessRecord ends in /u0a<WallPanel uid>i.
STATE_SH = (
    "dumpsys activity activities | grep -m1 mResumedActivity; echo " + MARK + "; "
    "grep -E '^(MemAvailable|SwapFree|SwapTotal):' /proc/meminfo; echo " + MARK + "; "
    "wp=$(pidof " + WALLPANEL_PKG + "); echo wp=$wp; "
    "u=$(stat -c %u /data/data/" + WALLPANEL_PKG + " 2>/dev/null); "
    "echo renderer=$(dumpsys activity processes | grep -oE \"ProcessRecord\\{[0-9a-f]+ [0-9]+:com.android.webview:sandboxed[^/]*/u0a$((u-10000))i\" "
    "| head -1 | sed -E 's/.*\\{[0-9a-f]+ ([0-9]+):.*/\\1/'); "
    "[ -n \"$wp\" ] && echo wpnice=$(cut -d' ' -f19 /proc/$wp/stat) wpcpuset=$(cat /proc/$wp/cpuset); "
    "echo instances=$(dumpsys activity activities | grep -c 'Hist #.*BrowserActivityNative'); echo " + MARK + "; "
    "logcat -b events -d -t 300 -v epoch 2>/dev/null | grep -E 'am_kill|am_proc_died|killinfo|am_low_memory'"
)


def parse_state(text: str) -> dict:
    parts = text.split(MARK)
    while len(parts) < 4:
        parts.append("")
    st = {"front": None, "front_pkg": None, "avail_kb": None, "swapfree_kb": None,
          "swaptotal_kb": None, "wp": None, "renderer": None, "instances": None,
          "wpnice": None, "wpcpuset": None, "kills": []}
    m = re.search(r"ActivityRecord\{\S+ u\d+ (\S+)", parts[0])
    if m:
        st["front"] = m.group(1)
        st["front_pkg"] = m.group(1).split("/")[0]
    for key, name in (("avail_kb", "MemAvailable"), ("swapfree_kb", "SwapFree"),
                      ("swaptotal_kb", "SwapTotal")):
        m = re.search(name + r":\s+(\d+)", parts[1])
        if m:
            st[key] = int(m.group(1))
    for key in ("wp", "renderer", "instances", "wpnice"):
        m = re.search(r"\b" + key + r"=(-?\d+)", parts[2])
        if m:
            st[key] = int(m.group(1))
    m = re.search(r"wpcpuset=(\S+)", parts[2])
    if m:
        st["wpcpuset"] = m.group(1)
    st["kills"] = parse_kills(parts[3])
    return st


def parse_kills(text: str) -> list[dict]:
    """Kill/death events from `logcat -b events -v epoch` lines -> [{t, pid, pkg, tag, reason}]."""
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*(\d+\.\d+)\s+\d+\s+\d+\s+\w\s+(am_kill|am_proc_died|killinfo|am_low_memory)\s*:\s*\[(.*)\]", line)
        if not m:
            continue
        t, tag, body = float(m.group(1)), m.group(2), m.group(3)
        f = [x.strip() for x in body.split(",")]
        ev = {"t": t, "tag": tag, "pid": None, "pkg": None, "reason": ""}
        if tag in ("am_kill", "am_proc_died") and len(f) >= 3:
            ev["pid"], ev["pkg"] = _int(f[1]), f[2]
            ev["reason"] = f[-1] if tag == "am_kill" else ""
        elif tag == "killinfo" and len(f) >= 2:   # lmkd: [pid, uid, oom_adj, ...]
            ev["pid"], ev["reason"] = _int(f[0]), "lmkd adj " + (f[2] if len(f) > 2 else "?")
        out.append(ev)
    return out


def _int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


NICE_FILE = "/data/local/tmp/echo_mem_nice.txt"   # "tid nice" of each thread before slimming
# Thread nice = field 17 after the "pid (comm) " prefix (comm may contain spaces).
_NICE_OF = "$(sed 's/.*) //' /proc/$t/stat 2>/dev/null | cut -d' ' -f17)"


def _slim_sh(pids, nice: int) -> str:
    """Move every thread of the pids to the background cpuset/stune group and raise (never
    lower) its nice to `nice`. toybox `renice -n` is an increment, so the shell records each
    thread's nice first (NICE_FILE on the Echo; an existing file from an earlier slim is kept,
    because it holds the true originals) and applies the difference."""
    ps = " ".join(str(p) for p in pids if p)
    if not ps:
        return "true"
    return (f"f={NICE_FILE}; : > $f.new; "
            f"for p in {ps}; do for t in /proc/$p/task/*; do t=${{t##*/}}; n={_NICE_OF}; "
            f"[ -n \"$n\" ] || continue; echo \"$t $n\" >> $f.new; "
            f"echo $t > /dev/cpuset/background/tasks 2>/dev/null; "
            f"echo $t > /dev/stune/background/tasks 2>/dev/null; "
            f"[ \"$n\" -lt {nice} ] && renice -n $(({nice}-n)) -p $t >/dev/null 2>&1; done; done; "
            f"if [ -s $f ]; then cat $f.new >> $f; rm $f.new; else mv $f.new $f; fi; echo ok")


def _unslim_sh(pids) -> str:
    """Put the threads back in the foreground cpuset/stune group and restore each recorded
    thread's original nice (first record per thread wins). Works without pids too: the record
    file alone is enough after a listener crash."""
    ps = " ".join(str(p) for p in pids if p)
    move = (f"for p in {ps}; do for t in /proc/$p/task/*; do t=${{t##*/}}; "
            f"echo $t > /dev/cpuset/foreground/tasks 2>/dev/null; "
            f"echo $t > /dev/stune/foreground/tasks 2>/dev/null; done; done; ") if ps else ""
    return (move + f"f={NICE_FILE}; if [ -f $f ]; then seen=' '; while read t n; do "
            f"case \"$seen\" in *\" $t \"*) continue;; esac; seen=\"$seen$t \"; "
            f"[ -d /proc/$t ] || continue; c={_NICE_OF}; "
            f"[ -n \"$c\" ] && [ \"$c\" != \"$n\" ] && renice -n $((n-c)) -p $t >/dev/null 2>&1; "
            f"done < $f; rm -f $f; fi; echo ok")


class Steward:
    def __init__(self, serial=DEFAULT_SERIAL, adb="adb", enabled=None, log=print,
                 publish=None, dashboard_url=None, state_path=None, clock=time.monotonic):
        self.serial = serial
        self.adb = adb
        self.enabled = (os.environ.get("ECHO_MEM", "1") != "0") if enabled is None else enabled
        self.log = log
        self.publish = publish            # callable(json_str) -> WallPanel MQTT command topic
        self.dashboard_url = dashboard_url
        self.clock = clock
        self.interval = _env("ECHO_MEM_INTERVAL", 45)
        self.log_every = _env("ECHO_MEM_LOG_EVERY", 600)
        self.nice = _env("ECHO_MEM_NICE", 10)
        self.low_kb = _env("ECHO_MEM_LOW_KB", 120000)
        self.kill_cached = os.environ.get("ECHO_MEM_KILL_CACHED", "1") != "0"
        self.cooldown = _env("ECHO_MEM_KILL_COOLDOWN", 300)
        self.blank = os.environ.get("ECHO_MEM_BLANK", "0") == "1"
        self.state_path = state_path or os.path.expanduser(
            os.environ.get("ECHO_MEM_STATE", "~/.cache/echo-listener/echo_memory_state.json"))
        self.lock = threading.Lock()
        self.slimmed = None               # dict(pids=[...], blanked=bool) while slimmed
        self.last_trim = -1e9
        self.last_summary = -1e9
        self.seen_kills = set()
        self.front_pid = {}
        self.started = False

    # ---------- plumbing ----------
    def _shell(self, script: str, timeout=6.0) -> str:
        r = subprocess.run([self.adb, "-s", self.serial, "shell", script],
                           capture_output=True, text=True, timeout=timeout)
        return r.stdout

    def _safe(self, fn, *a):
        try:
            return fn(*a)
        except Exception as e:   # never let the steward hurt the listener
            self.log(f"echo_mem: {fn.__name__} failed: {type(e).__name__}: {e}")
            return None

    def _bg(self, fn, *a):
        if self.enabled:
            threading.Thread(target=self._safe, args=(fn,) + a, daemon=True).start()

    def _save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"slimmed": self.slimmed, "serial": self.serial, "t": time.time()}, f)
        os.replace(tmp, self.state_path)

    def _clear(self):
        try:
            os.remove(self.state_path)
        except FileNotFoundError:
            pass

    # ---------- public API (all non-blocking) ----------
    def start(self):
        """Undo anything a previous run left (fail-safe), then start the slow background check."""
        if not self.enabled or self.started:
            return
        self.started = True
        self._bg(self.recover_sync)
        if self.interval > 0:
            def loop():
                while True:
                    time.sleep(self.interval)
                    self._safe(self.check_sync, "tick")
            threading.Thread(target=loop, daemon=True, name="echo_mem").start()

    def before_heavy_app(self):
        """Call just before launching Spotify (or another heavy app): free room first."""
        self._bg(self.slim_sync, "launch")

    def on_home(self):
        """Call on "go home" / dashboard navigation: undo everything and dedupe dashboards."""
        self._bg(self.home_sync)

    def on_wake(self):
        """Wake word: WallPanel (voice overlay) is about to come to the front; give it full speed."""
        self._bg(self.unslim_sync, "wake")

    def on_done(self, delay=3.0):
        """Reply finished; media_duck may have returned to Spotify. Re-check shortly."""
        if self.enabled:
            t = threading.Timer(delay, self._safe, args=(self.check_sync, "done"))
            t.daemon = True
            t.start()

    # ---------- synchronous workers ----------
    def recover_sync(self):
        try:
            with open(self.state_path) as f:
                saved = json.load(f)
        except (FileNotFoundError, ValueError):
            saved = None
        if saved and saved.get("slimmed"):
            self.log("echo_mem: found state from an earlier run; restoring WallPanel priority")
            self.slimmed = saved["slimmed"]
            self.unslim_sync("recover")
        else:
            self._clear()
        self.check_sync("start")

    def read_state(self) -> dict:
        return parse_state(self._shell(STATE_SH))

    def check_sync(self, why="tick"):
        st = self.read_state()
        self._watch(st)
        with self.lock:
            other_front = st["front_pkg"] and st["front_pkg"] != WALLPANEL_PKG
            if other_front and not self.slimmed:
                self._slim(st, why)
            elif not other_front and self.slimmed:
                self._unslim(st, why)
            elif other_front and st["avail_kb"] is not None and st["avail_kb"] < self.low_kb:
                self._trim(why + " low-mem guard", force=False)
            elif other_front and self.slimmed and st["wp"] and st["wpnice"] == 0:
                # WallPanel restarted or Android reset it: apply again
                self._slim(st, why + " reapply")
        return st

    def slim_sync(self, why="launch"):
        st = self.read_state()
        with self.lock:
            self._slim(st, why)
        return st

    def unslim_sync(self, why="restore"):
        st = None
        try:
            st = self.read_state()
        except Exception as e:
            self.log(f"echo_mem: state read failed during unslim ({e}); using saved pids")
        with self.lock:
            self._unslim(st, why)
        return st

    def home_sync(self):
        st = self.unslim_sync("home")
        if st and (st.get("instances") or 0) > 1:
            n = st["instances"]
            self._shell(f"am start -n {WALLPANEL} -f 0x10008000")   # NEW_TASK|CLEAR_TASK
            self.log(f"echo_mem: {n} stacked dashboard activities -> relaunched as one")
        return st

    # ---------- actions (caller holds self.lock) ----------
    def _slim(self, st, why):
        pids = [p for p in (st.get("wp"), st.get("renderer")) if p]
        if not pids:
            return
        blanked = bool(self.blank and self.publish)
        self.slimmed = {"pids": pids, "blanked": blanked}
        self._save()                       # record first, so a crash can be undone
        self._shell(_slim_sh(pids, self.nice))
        if blanked:
            self.publish(json.dumps({"url": "about:blank"}))
        self._trim(why, force=True)
        self.log(f"echo_mem: slim ({why}): {st.get('front_pkg')} in front; WallPanel {pids} -> "
                 f"cpu0 nice {self.nice}{', page blanked' if blanked else ''}; "
                 f"avail {_mb(st.get('avail_kb'))}")

    def _unslim(self, st, why):
        if not self.slimmed:
            self._clear()
            return
        pids = set(self.slimmed.get("pids") or [])
        if st:
            pids |= {p for p in (st.get("wp"), st.get("renderer")) if p}
        self._shell(_unslim_sh(sorted(pids)))
        if self.slimmed.get("blanked") and self.publish and self.dashboard_url:
            self.publish(json.dumps({"url": self.dashboard_url}))
        self.slimmed = None
        self._clear()
        self.log(f"echo_mem: unslim ({why}): WallPanel back to normal priority")

    def _trim(self, why, force):
        now = self.clock()
        if now - self.last_trim < self.cooldown:
            return
        self.last_trim = now
        cmds = [f"am send-trim-memory {WALLPANEL_PKG} MODERATE >/dev/null 2>&1"]
        if self.kill_cached:
            cmds.insert(0, "am kill-all")
        self._shell("; ".join(cmds) + "; echo ok")
        if not force:
            self.log(f"echo_mem: trimmed ({why})")

    # ---------- watching ----------
    def _watch(self, st):
        now = self.clock()
        front = st.get("front_pkg")
        for ev in st.get("kills", []):
            key = (ev["t"], ev["tag"], ev["pid"])
            if key in self.seen_kills:
                continue
            self.seen_kills.add(key)
            if not self.started_watch_ready():
                continue
            if ev["pkg"] in WATCH_PKGS or (front and ev["pkg"] == front) or ev["tag"] == "killinfo":
                self.log(f"echo_mem: KILL {ev['tag']} {ev['pkg'] or ''} pid {ev['pid']} "
                         f"{ev['reason']} (front={front}, avail {_mb(st.get('avail_kb'))})")
        if len(self.seen_kills) > 2000:
            self.seen_kills = set(list(self.seen_kills)[-500:])
        self._watch_ready = True
        if now - self.last_summary >= self.log_every:
            self.last_summary = now
            self.log(self.summary(st))

    def started_watch_ready(self):
        # the first read only learns what is already in the buffer; report kills after that
        return getattr(self, "_watch_ready", False)

    def summary(self, st) -> str:
        sw = (f"{_mb(st['swaptotal_kb'] - st['swapfree_kb'])}/{_mb(st['swaptotal_kb'])}"
              if st.get("swaptotal_kb") and st.get("swapfree_kb") is not None else "?")
        return (f"echo_mem: front={st.get('front_pkg')} avail={_mb(st.get('avail_kb'))} "
                f"swap_used={sw} dashboards={st.get('instances')} "
                f"slim={'on' if self.slimmed else 'off'}")


def _mb(kb):
    return f"{kb // 1024}MB" if isinstance(kb, int) else "?"


_DEFAULT = None


def default(**kw) -> Steward:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Steward(**kw)
    return _DEFAULT
