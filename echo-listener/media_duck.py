"""Pause the Echo's media while the voice assistant listens and talks, then resume it.

Problem: music or a podcast playing on the Echo (Spotify, etc.) goes straight into the Echo's
own mic. It drowns out the command after the wake word and causes false wakes.

What this module does (all adb work runs in a background thread; nothing blocks the audio path):

  on_wake(serial)     One adb round trip: reads `dumpsys media_session` and the resumed activity.
                      If a session is PLAYING (state=3) it sends a media PAUSE key (input keyevent) in the same
                      shell call and remembers what it paused (package, track id, position).
                      With ECHO_DUCK_SWITCH=1, if another app (e.g. Spotify) is in front, it
                      brings WallPanel to the front so the voice overlay can be seen.
  on_done(heard)      Call after the reply has finished playing (after the listener's mute and
                      cooldown). Resumes with a media PLAY key only if WE paused it and it is
                      still paused on the same track at about the same position, nothing else is
                      playing, it was paused less than ECHO_DUCK_MAX_HOLD seconds ago, and the
                      heard command was not "pause/stop ...". Then returns to the previous app
                      if we switched away from it and WallPanel is still in front (not after a
                      navigation command such as "go home" or "Claude ...").
  on_hold(heard)      Instead of on_done, when the reply was cut and the next command starts at once: nothing is
                      resumed yet, the next on_done does it (or not, if this command asked to stop).
  media_playing()     Cached playing state from the last check (for a stricter wake mode).

Settings (environment):
  ECHO_DUCK=1          on (default). 0 turns the module into a no-op.
  ECHO_DUCK_SWITCH=1   bring WallPanel to the front on wake and go back afterwards (default 1).
  ECHO_DUCK_MAX_HOLD   seconds; never resume after a pause older than this (default 300).

Fast path: at the wake word it also pauses Spotify through the official Web API from
the host (spotify_host / spotify_echo, warm HTTPS connection, cached token and device id), which
stops the music in a few hundred ms. The adb keyevent above stays as the fallback, in parallel
(`input keyevent` took 2-10 s on the loaded Echo). A Web API pause is resumed with the Web API.
ECHO_DUCK_API=0 turns the fast path off.

The module never plays sound and never changes the volume.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time

PLAYING, PAUSED, STOPPED, ERROR = 3, 2, 1, 7
WALLPANEL = "xyz.wallpanel.app/.ui.activities.BrowserActivityNative"
WALLPANEL_PKG = WALLPANEL.split("/")[0]
DEFAULT_SERIAL = os.environ.get("ECHO_SERIAL", "192.0.2.10:5555")   # network adb: works with the USB cable unplugged
# `cmd media_session dispatch` would take 0.02 s, but adbd runs as root on this Echo and then it
# fails with "packageName may not be empty" (exit 255), so nothing was ever paused.
# `input keyevent` (KEYCODE_MEDIA_PLAY 126 / KEYCODE_MEDIA_PAUSE 127) works as root; it starts a
# Java process and takes about 2 s under the dashboard's load.
CMD_PLAY, CMD_PAUSE = "input keyevent 126", "input keyevent 127"
WAKE_TIMEOUT = 9.0   # dumpsys + input keyevent + sleep 0.5 + dumpsys

STOP_WORDS = re.compile(r"\b(pause|stop|quiet|silence|shut up|mute|turn (it )?off|enough)\b", re.I)
NAV_WORDS = re.compile(
    r"^\W*(?:(?:hey )?jarvis\W+)?(?:claude|claud|clawed|clawd|claw|clod|clog|cloud|go (?:home|back)|home|"
    r"show|open|launch|start|spotify|dashboard)\b", re.I)

MARK = "@@DUCK@@"
# One shell round trip: state, resumed activity, and (on wake) a conditional pause.
WAKE_SH = (
    f"s=$(dumpsys media_session); echo \"$s\"; echo {MARK}; "
    f"dumpsys activity activities | grep -m1 mResumedActivity; echo {MARK}; "
    f"if echo \"$s\" | grep -q 'state=PlaybackState {{state=3,'; then {CMD_PAUSE} "
    f"&& echo PAUSED && sleep 0.5 && echo {MARK} && dumpsys media_session; fi"
)
STATE_SH = (
    "dumpsys media_session; echo " + MARK + "; "
    "dumpsys activity activities | grep -m1 mResumedActivity; echo " + MARK
)


def _flag(name, default):
    return os.environ.get(name, default).strip().lower() in ("1", "on", "true", "yes")


def parse_sessions(text: str) -> list[dict]:
    """Parse `dumpsys media_session` into [{package, active, state, position, item}]."""
    out, cur = [], None
    in_stack = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Sessions Stack"):
            in_stack = True
            continue
        if not in_stack:
            continue
        if s.startswith("Audio playback") or (line and not line.startswith(" ")):
            break
        m = re.match(r"package=(\S+)", s)
        if m:
            cur = {"package": m.group(1), "active": False, "state": None,
                   "position": None, "item": None}
            out.append(cur)
            continue
        if cur is None:
            continue
        if s.startswith("active="):
            cur["active"] = s.split("=", 1)[1].strip() == "true"
        elif s.startswith("state=PlaybackState"):
            g = lambda k: re.search(r"\b" + k + r"=(-?\d+)", s)
            st, pos, item = g("state"), g("position"), re.search(r"active item id=(-?\d+)", s)
            cur["state"] = int(st.group(1)) if st else None
            cur["position"] = int(pos.group(1)) if pos else None
            cur["item"] = int(item.group(1)) if item else None
    return out


def parse_resumed(text: str) -> str | None:
    """'mResumedActivity: ActivityRecord{x u0 pkg/.Act t51}' -> 'pkg/.Act'."""
    m = re.search(r"mResumedActivity: ActivityRecord\{\S+ \S+ (\S+/\S+)", text)
    return m.group(1) if m else None


def playing_session(sessions):
    for s in sessions:
        if s["state"] == PLAYING:
            return s
    return None


class MediaDuck:
    def __init__(self, serial=DEFAULT_SERIAL, adb="adb", enabled=None, switch=None,
                 max_hold=None, runner=None, log=print):
        self.serial = serial
        self.adb = adb
        self.enabled = _flag("ECHO_DUCK", "1") if enabled is None else enabled
        self.switch = _flag("ECHO_DUCK_SWITCH", "1") if switch is None else switch
        self.max_hold = float(os.environ.get("ECHO_DUCK_MAX_HOLD", "300")) if max_hold is None else max_hold
        self.runner = runner or self._adb_shell
        self.log = log
        self.lock = threading.Lock()
        self.paused = None          # {"package", "item", "position", "t"} when we paused something
        self.keep = False           # a command whose reply was cut asked to stop: do not resume
        self.switched_from = None   # component that was in front before we raised WallPanel
        self._playing = False
        self._wake_thread = None
        self.api = _flag("ECHO_DUCK_API", "1") if runner is None else False   # tests use the adb path
        self.api_paused = None      # monotonic time the Web API paused Spotify (resume with the API)
        self.api_done = threading.Event()
        self.api_done.set()
        self._api_thread = None

    # ---- Web API fast path ----
    def _spotify(self):
        try:
            import spotify_echo
            return spotify_echo._api()
        except Exception:
            return None

    def api_pause_sync(self):
        """PUT /me/player/pause on the Echo's device. 2xx = it was playing and is now paused;
        Spotify answers 403 when nothing is playing."""
        t0 = time.monotonic()
        try:
            sh = self._spotify()
            if sh is None:
                return
            try:
                sh._player("PUT", "/me/player/pause")
            except sh.SpotifyError as e:
                if "refused" not in str(e) and "not running" not in str(e) and "not online" not in str(e):
                    self.log(f"media_duck: Web API pause failed: {e}")
                return
            self.api_paused = time.monotonic()
            self.log(f"media_duck: paused Spotify via the Web API in {(self.api_paused - t0) * 1000:.0f} ms")
        except Exception as e:
            self.log(f"media_duck: Web API pause error: {type(e).__name__}: {e}")
        finally:
            self.api_done.set()

    def api_resume_sync(self):
        sh = self._spotify()
        if sh is None:
            return False
        try:
            sh._player("PUT", "/me/player/play")
            return True
        except Exception as e:
            self.log(f"media_duck: Web API resume failed: {type(e).__name__}: {e}")
            return False

    # ---- adb ----
    def _adb_shell(self, script: str, timeout=4.0) -> str:
        r = subprocess.run([self.adb, "-s", self.serial, "shell", script], capture_output=True,
                           text=True, timeout=timeout)
        return r.stdout

    def _run(self, script, timeout=4.0):
        try:
            return self.runner(script, timeout) or ""
        except Exception as e:  # adb missing, timeout, device gone: never break the listener
            self.log(f"media_duck: adb failed: {type(e).__name__}: {e}")
            return ""

    # ---- public, non-blocking ----
    def media_playing(self) -> bool:
        return self._playing

    def start_poller(self, interval=5.0):
        """Optional: keep media_playing() fresh (one cheap dumpsys every `interval` s), e.g. to
        pick a stricter wake-word service while music plays (see wake_addr)."""
        def loop():
            while True:
                out = self._run("dumpsys media_session | grep -c 'state=PlaybackState {state=3,'", 3.0)
                if out.strip().isdigit():
                    self._playing = int(out.strip()) > 0
                time.sleep(interval)
        threading.Thread(target=loop, name="media-duck-poll", daemon=True).start()

    def wake_addr(self, normal, strict=None):
        """The wake-word service to use now: `strict` (e.g. a second openWakeWord on port
        10401 with --threshold 0.8 --trigger-level 3) while media plays, else `normal`."""
        return strict if (strict and self.enabled and self._playing) else normal

    def on_wake(self, serial=None):
        if not self.enabled:
            return None
        if serial:
            self.serial = serial
        # api_paused may still be set here (on_hold): the pause sent now is refused, and that music is still ours to resume
        if self.api:
            self.api_done.clear()
            self._api_thread = threading.Thread(target=self.api_pause_sync, name="media-duck-api", daemon=True)
            self._api_thread.start()
        t = threading.Thread(target=self.wake_sync, name="media-duck-wake", daemon=True)
        self._wake_thread = t
        t.start()
        return t

    def on_hold(self, heard=None):
        if heard and STOP_WORDS.search(heard):
            self.keep = True

    def on_done(self, heard=None, serial=None):
        if not self.enabled:
            return None
        if serial:
            self.serial = serial
        t = threading.Thread(target=self.done_sync, args=(heard,), name="media-duck-done", daemon=True)
        t.start()
        return t

    # ---- synchronous logic (used by the threads and by the tests) ----
    def wake_sync(self):
        with self.lock:
            out = self._run(WAKE_SH, WAKE_TIMEOUT)
            parts = out.split(MARK)
            sessions = parse_sessions(parts[0]) if parts else []
            front = parse_resumed(parts[1]) if len(parts) > 1 else None
            did_pause = len(parts) > 2 and "PAUSED" in parts[2]
            ps = playing_session(sessions)
            self._playing = ps is not None
            if did_pause and ps:
                # the position while playing is stale (as of the last update); use the one
                # reported just after the pause when the session already shows PAUSED
                after = parse_sessions(parts[3]) if len(parts) > 3 else []
                now = next((s for s in after if s["package"] == ps["package"]
                            and s["state"] == PAUSED), None)
                self.paused = {"package": ps["package"],
                               "item": (now or ps)["item"],
                               "position": now["position"] if now else None,
                               "t": time.monotonic()}
                self.log(f"media_duck: paused {ps['package']} for the voice command")
            if self.switch and front and not front.startswith(WALLPANEL_PKG + "/"):
                self._run(f"am start -n {WALLPANEL} -f 0x00020000")   # REORDER_TO_FRONT: never stack a 2nd dashboard
                self.switched_from = front
                self.log(f"media_duck: raised WallPanel over {front}")

    def done_sync(self, heard=None):
        self.api_done.wait(5)
        stop, self.keep = self.keep or bool(heard and STOP_WORDS.search(heard)), False
        if self.api_paused is not None:   # the Web API paused it: resume the same way, no adb wait
            t, self.api_paused = self.api_paused, None
            with self.lock:
                self.paused = None        # (the adb fallback may also have seen it playing)
            if stop:
                self.log("media_duck: not resuming Spotify: the command asked to stop or pause")
            elif time.monotonic() - t > self.max_hold:
                self.log("media_duck: not resuming Spotify: paused too long ago")
            elif self.api_resume_sync():
                self.log("media_duck: resumed Spotify via the Web API")
            wt = self._wake_thread
            if wt is not None and wt is not threading.current_thread():
                wt.join(timeout=WAKE_TIMEOUT + 1)
            with self.lock:
                self.paused = None        # resumed above; only the app switch below is left
        wt = self._wake_thread
        if wt is not None and wt is not threading.current_thread():
            wt.join(timeout=WAKE_TIMEOUT + 1)   # a very short command must not overtake the pause
        with self.lock:
            paused, self.paused = self.paused, None
            switched, self.switched_from = self.switched_from, None
            if not paused and not switched:
                return
            out = self._run(STATE_SH)
            parts = out.split(MARK)
            sessions = parse_sessions(parts[0]) if parts else []
            front = parse_resumed(parts[1]) if len(parts) > 1 else None
            if paused:
                why = self._resume_veto(paused, sessions, stop)
                if why:
                    self.log(f"media_duck: not resuming {paused['package']}: {why}")
                else:
                    self._run(CMD_PLAY, WAKE_TIMEOUT)
                    self.log(f"media_duck: resumed {paused['package']}")
            if switched:
                if heard and NAV_WORDS.search(heard):
                    self.log("media_duck: navigation command; staying on WallPanel")
                elif front and not front.startswith(WALLPANEL_PKG + "/"):
                    self.log(f"media_duck: {front} is in front now; not switching back")
                else:
                    pkg = switched.split("/")[0]
                    self._run(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
                    self.log(f"media_duck: back to {pkg}")

    def _resume_veto(self, paused, sessions, stop):
        if stop:
            return "the command asked to stop or pause"
        if time.monotonic() - paused["t"] > self.max_hold:
            return "paused too long ago"
        if not sessions:
            return "could not read media sessions"
        if playing_session(sessions):
            return "something is already playing"
        same = [s for s in sessions if s["package"] == paused["package"]]
        if not same:
            return "the session is gone"
        s = same[0]
        if s["state"] != PAUSED:
            return f"state is {s['state']}, not paused"
        if paused["item"] not in (None, -1) and s["item"] != paused["item"]:
            return "a different track is loaded"
        if paused["position"] is not None and s["position"] is not None \
                and abs(s["position"] - paused["position"]) > 3000:
            return "the position moved (the user changed it)"
        return None


_default = None


def default() -> MediaDuck:
    """Shared instance for the listener (lazy so importing never touches adb)."""
    global _default
    if _default is None:
        _default = MediaDuck()
    return _default
