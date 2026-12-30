#!/usr/bin/env python3
"""dog-camera: a Reolink camera (in Home Assistant) wired into our stack.
- Watches the camera's own AI detections (pet, person) through Home Assistant and keeps the Dog tab's status.
- Saves a clip of each detection to this computer (~/.local/share/dog-clips, folder 700, files 600): ffmpeg copies go2rtc's RTSP re-stream
  (no re-encoding) from the detection until TAIL_S after it clears. A PreRoll (one always-on ffmpeg copying the same stream into a few
  short segments in /dev/shm) supplies the seconds before the detection: they are joined in front of the live part (DOGCAM_PREROLL=0:
  off, the clip then misses the first 0 to 4 s, until the camera's next keyframe). Oldest clips go after KEEP_DAYS or when the folder passes KEEP_BYTES.
- Sends a phone notification when the dog is seen while the owner's phone is off the home Wi-Fi (at most one per NOTIFY_GAP_S).
- Privacy mode: when the owner's phone joins the home Wi-Fi the lens is covered, when it leaves it is uncovered; a change made by hand sticks
  until the next join or leave. Only transitions act, and unknown or unavailable readings change nothing.
- 127.0.0.1:5191: GET /status (the Dog tab's status), GET /health, POST /watch {"on": bool} (pause or resume clips and alerts),
  POST /clip (the bark alert's clip, ~26-28 s before the alert to BARK_TAIL_S after; answers its name before it is saved).
  DOGCAM_TRIGGERS= (empty) turns off the clips of the camera's own detections, leaving only bark clips.
Stdlib only. DOGCAM=off for the service to exit at once. The camera's login is never seen here: Home Assistant holds it.
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PHONE_REMOTE = os.environ.get("DOGCAM_PHONE_REMOTE_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "phone-remote"))
sys.path.insert(0, PHONE_REMOTE)        # pr_ha (WebSocket client, go2rtc helpers) and pr_home (the Home Assistant token), read-only reuse

DEV = os.environ.get("DOGCAM_DEVICE", "camera_1")
ENT = {"pet": f"binary_sensor.{DEV}_pet", "person": f"binary_sensor.{DEV}_person", "privacy": f"switch.{DEV}_privacy_mode",
       "camera": os.environ.get("PR_HA_CAMERA", "camera.camera_1_fluent"),
       "phone": os.environ.get("DOGCAM_PHONE", "sensor.phone_wi_fi_connection")}
# The pre-roll and bark clips run only while
# every phone listed here reads as off the home Wi-Fi; a phone that cannot be read counts as home (fail closed). Comma-separated Wi-Fi
# sensors.
AWAY_PHONES = tuple(e for e in os.environ.get("DOGCAM_AWAY_PHONES", ENT["phone"]).split(",") if e)
HOME_SSID = os.environ.get("DOGCAM_HOME_SSID", "HomeWifi")
NOTIFY = os.environ.get("DOGCAM_NOTIFY", "mobile_app_phone")
NOTIFY_KINDS = tuple(k for k in os.environ.get("DOGCAM_NOTIFY_KINDS", "pet").split(",") if k)
CAMERA_URL = os.environ.get("DOGCAM_URL", "https://echo-host.example.ts.net:8443/#dogcam")
CLIPS = os.path.expanduser(os.environ.get("DOGCAM_CLIPS", "~/.local/share/dog-clips"))
STATE = os.path.expanduser(os.environ.get("DOGCAM_STATE", "~/.local/state/dog-camera/state.json"))
PORT = int(os.environ.get("DOGCAM_PORT", "5191"))
# the camera detections that start a clip; DOGCAM_TRIGGERS= (empty) records none of them, for when
# only bark clips are wanted: the bark alert asks for its clip through POST /clip)
TRIGGERS = tuple(k for k in os.environ.get("DOGCAM_TRIGGERS", "pet,person").split(",") if k in ("pet", "person"))
TAIL_S, MIN_CLIP_S, MAX_CLIP_S = 15.0, 4.0, 180
BARK_TAIL_S = 30.0          # a bark clip records this long after the alert asks for it (a later bark alert extends it)
KEEP_DAYS, KEEP_BYTES = 14, 10 * 1024 ** 3
NOTIFY_GAP_S = 600.0
RETRY_S = 10                # a clip that could not start (the camera is away for a moment) is tried again this often
PREROLL_DIR = os.environ.get("DOGCAM_PREROLL_DIR", "/dev/shm/dog-camera-preroll")
PROBE_BYTES = os.environ.get("DOGCAM_PROBE_BYTES", "3000000")     # the HD main stream's keyframe is ~340 KB; 32 KB could not find its size
PREROLL_SEG_S, PREROLL_WRAP, PREROLL_TAKE = 2, 16, 4    # 2 s per segment (the main stream has a keyframe every 2 s), 16 kept, the newest 4 complete ones used (~6-8 s before the trigger)
PREROLL_TAKE_BARK = 14      # a bark alert comes after 5 dog sounds in up to 60 s, so its clip starts further back: ~26-28 s before
HA_URL = os.environ.get("ECHO_HA_URL", "http://127.0.0.1:8123")


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def enabled():
    return os.environ.get("DOGCAM", "on").lower() not in ("off", "0", "false", "no")


def preroll_enabled():
    return os.environ.get("DOGCAM_PREROLL", "on").lower() not in ("off", "0", "false", "no")


# ---------------------------------------------------------------- pure logic
class Sessions:
    """Detections -> clip sessions. A session starts at the first ON of pet or person and ends tail_s after every trigger is OFF
    (a gap shorter than that, a dog stepping out of view for a moment, stays one session)."""

    def __init__(self, tail_s=TAIL_S, triggers=TRIGGERS):
        self.tail_s, self.triggers = tail_s, triggers
        self.on = {k: False for k in triggers}
        self.active = None            # {"kind", "t0"}
        self.off_since = None

    def feed(self, kind, on, now):
        if kind not in self.triggers:
            return []
        self.on[kind] = bool(on)
        out = []
        if on:
            self.off_since = None
            if self.active is None:
                self.active = {"kind": kind, "t0": now}
                out.append(("start", kind, now))
        elif self.active is not None and not any(self.on.values()):
            self.off_since = now
        return out

    def tick(self, now):
        if self.active is not None and self.off_since is not None and now - self.off_since >= self.tail_s:
            a, self.active, self.off_since = self.active, None, None
            return [("end", a["kind"], a["t0"])]
        return []


def presence(state):
    """'home' when the phone is on the home Wi-Fi, 'away' when it clearly is not, None when we cannot tell (nothing changes then)."""
    if state in (None, "", "unknown", "unavailable"):
        return None
    return "home" if state == HOME_SSID else "away"


class PrivacyAuto:
    """The lens cover follows the owner's phone, on transitions only (the first reading after a start only sets the baseline)."""

    def __init__(self):
        self.last = None

    def update(self, state):
        now = presence(state)
        if now is None or now == self.last:
            return None
        before, self.last = self.last, now
        if before is None:
            return None
        return "on" if now == "home" else "off"


LEFTOVERS = (".part", ".live.ts", ".list", ".join")     # what a crashed or killed recording leaves behind; a live one is rewritten every second
LEFTOVER_AGE_S = 3600


def prune(folder, now, keep_days=KEEP_DAYS, keep_bytes=KEEP_BYTES):
    """Remove clips older than keep_days, then the oldest until the folder is under keep_bytes. Only *.mp4 files inside folder
    (one level of date folders) are counted; recording leftovers (LEFTOVERS) untouched for an hour are removed too. Returns the removed paths."""
    files, stale = [], []
    for d in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        sub = os.path.join(folder, d)
        if not os.path.isdir(sub):
            continue
        for f in os.listdir(sub):
            if f.endswith(LEFTOVERS):
                p = os.path.join(sub, f)
                try:
                    if now - os.stat(p).st_mtime > LEFTOVER_AGE_S:
                        stale.append(p)
                except OSError:
                    pass
            elif f.endswith(".mp4"):
                p = os.path.join(sub, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, p))
    files.sort()
    removed, total = [], sum(s for _m, s, _p in files)
    for p in stale:
        try:
            os.remove(p)
        except OSError:
            continue
        removed.append(p)
    for m, s, p in files:
        if now - m > keep_days * 86400 or total > keep_bytes:
            try:
                os.remove(p)
            except OSError:
                continue
            removed.append(p)
            total -= s
    for d in os.listdir(folder) if os.path.isdir(folder) else []:
        sub = os.path.join(folder, d)
        if os.path.isdir(sub) and not os.listdir(sub):
            try:
                os.rmdir(sub)
            except OSError:
                pass
    return removed


def clip_path(folder, kind, when):
    t = datetime.datetime.fromtimestamp(when)
    return os.path.join(folder, t.strftime("%Y-%m-%d"), t.strftime("%H%M%S") + f"-{kind}.mp4")


def ffmpeg_cmd(url, out, max_s=MAX_CLIP_S):
    return ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-probesize", PROBE_BYTES, "-analyzeduration", "0", "-i", url, "-c", "copy",
            "-t", str(max_s), "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "-y", out]


def preroll_cmd(url, folder):
    return ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-probesize", PROBE_BYTES, "-analyzeduration", "0", "-i", url, "-c", "copy",
            "-f", "segment", "-segment_time", str(PREROLL_SEG_S), "-segment_wrap", str(PREROLL_WRAP), "-segment_format", "mpegts",
            os.path.join(folder, "seg%d.ts")]


class PreRoll:
    """One always-running ffmpeg copying the camera stream into a ring of short mpegts segments (in RAM, folder 700). take() copies the
    newest complete ones aside for a clip. The ffmpeg is restarted with a growing pause when it dies."""

    def __init__(self, address_fn, folder=PREROLL_DIR, popen=subprocess.Popen, clock=time.time, log=log, take_n=PREROLL_TAKE, active_fn=lambda: True):
        self.address_fn, self.folder, self.popen, self.clock, self.log, self.take_n = address_fn, folder, popen, clock, log, take_n
        self.active_fn = active_fn      # False while the camera is asleep or watching is paused: no stream is opened then
        self.hold = os.path.join(folder, "hold")
        self.stop_ev = threading.Event()
        self.proc = self.thread = None
        self.pause = 5.0

    def _prepare(self):
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        os.chmod(self.folder, 0o700)
        for d in (self.folder, self.hold):
            os.makedirs(d, mode=0o700, exist_ok=True)
            for f in os.listdir(d):
                p = os.path.join(d, f)
                if os.path.isfile(p):
                    os.remove(p)        # leftovers of an earlier run

    def start(self):
        self._prepare()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="preroll")
        self.thread.start()

    def stop(self):
        self.stop_ev.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self.thread is not None:
            self.thread.join(timeout=10)
        shutil.rmtree(self.folder, ignore_errors=True)

    def _loop(self):
        while not self.stop_ev.is_set():
            if not self.active_fn():       # privacy mode / paused: opening the stream only makes go2rtc time out against the camera
                self.pause = 5.0
                self.stop_ev.wait(5.0)
                continue
            ran = self._cycle()
            self.pause = 5.0 if ran >= 30 else min(self.pause * 2, 60.0)
            self.stop_ev.wait(self.pause)

    def _cycle(self):
        """Start the ffmpeg and wait for it to end (or for stop). -> how many seconds it ran (0 when it could not start)."""
        t0 = self.clock()
        try:
            self.proc = self.popen(preroll_cmd(self.address_fn(), self.folder), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:      # noqa: BLE001  go2rtc without the camera, no ffmpeg: try again after the pause
            self.log(f"preroll: could not start ({type(e).__name__}: {e}); retrying in {self.pause:.0f} s")
            return 0.0
        while not self.stop_ev.is_set() and self.proc.poll() is None:
            self.stop_ev.wait(1.0)
        if not self.stop_ev.is_set():
            self.log(f"preroll: ffmpeg ended (code {self.proc.poll()}); restarting after a pause")
        return self.clock() - t0

    def select(self, now, min_end=0.0, n=None):
        """The newest complete segments (at most n, default take_n) as [(end_time, path)], oldest first. The newest file is still being
        written (or the ffmpeg is dead when it has not been touched for a while): nothing then."""
        segs = []
        for f in os.listdir(self.folder) if os.path.isdir(self.folder) else []:
            if f.startswith("seg") and f.endswith(".ts"):
                p = os.path.join(self.folder, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size > 0:
                    segs.append((st.st_mtime, p))
        segs.sort()
        if not segs or now - segs[-1][0] > 3 * 4 + PREROLL_SEG_S:
            return []
        done = [s for s in segs[:-1] if s[0] > min_end and now - s[0] <= PREROLL_WRAP * 4]
        return done[-(n or self.take_n):]

    def take(self, now, min_end=0.0, n=None):
        """Copy the chosen segments to the hold folder (the ring keeps overwriting) -> their paths, oldest first ([] when none)."""
        out = []
        for i, (_m, p) in enumerate(self.select(now, min_end, n)):
            dst = os.path.join(self.hold, f"{int(now)}-{i}.ts")
            try:
                shutil.copyfile(p, dst)
            except OSError:
                continue
            out.append(dst)
        return out


class Recorder:
    """One ffmpeg at a time, writing name.part and renaming it to .mp4 when it is a real clip (a fragmented MP4, so even a cut-off
    file plays)."""

    def __init__(self, address_fn, folder=CLIPS, popen=subprocess.Popen, clock=time.time, log=log, preroll=None):
        self.address_fn, self.folder, self.popen, self.clock, self.log = address_fn, folder, popen, clock, log
        self.preroll = preroll
        self.proc = self.path = self.kind = self.t0 = None
        self.final = None           # where the clip being recorded will be saved
        self.pre = []               # pre-roll segments held for the clip being recorded
        self.last_end = 0.0

    def recording(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, kind, pre_n=None):
        if self.proc is not None:
            return False
        final = clip_path(self.folder, kind, self.clock())
        os.makedirs(os.path.dirname(final), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(final), 0o700)
        part = final[:-4] + ".part"
        pre = []
        if self.preroll is not None:
            try:
                pre = self.preroll.take(self.clock(), self.last_end, pre_n)
            except Exception as e:      # noqa: BLE001  no pre-roll must not cost the clip
                self.log(f"clip: pre-roll unavailable ({type(e).__name__}: {e})")
            if not pre:
                self.log("clip: no pre-roll buffered, recording from now")
        self.proc = self.popen(ffmpeg_cmd(self.address_fn(), part), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.path, self.kind, self.t0, self.pre, self.final = part, kind, self.clock(), pre, final
        self.log(f"clip: recording {os.path.basename(final)}")
        return True

    def finish(self):
        """Stop (gracefully, so the file is finished) and keep the clip if it is long enough. -> the final path or None."""
        if self.proc is None:
            return None
        proc, part, t0, pre = self.proc, self.path, self.t0, self.pre
        self.proc = self.path = self.kind = self.t0 = self.final = None
        self.pre = []
        self.last_end = self.clock()
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        secs = self.clock() - t0
        final = part[:-5] + ".mp4"
        try:
            size = os.path.getsize(part)
        except OSError:
            self._drop(pre)
            return None
        if secs < MIN_CLIP_S or size < 20000:
            os.remove(part)
            self._drop(pre)
            self.log(f"clip: dropped (too short: {secs:.0f} s, {size} bytes)")
            return None
        pre_held = pre
        if pre:
            joined = self._join(pre, part)
            if joined:
                os.replace(joined, part)
                size = os.path.getsize(part)
            else:
                pre = []
            self._drop(pre_held)
        os.replace(part, final)
        os.chmod(final, 0o600)
        self.log(f"clip: saved {os.path.basename(final)} ({secs:.0f} s{' + pre-roll' if pre else ''}, {size // 1024} KB)")
        return final

    @staticmethod
    def _drop(files):
        for p in files:
            try:
                os.remove(p)
            except OSError:
                pass

    def _run(self, cmd):
        proc = self.popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            return -9

    def _join(self, pre, part):
        """pre-roll segments + the live part -> one fragmented MP4 (stream copy). The live MP4 is first remuxed to mpegts (mixing the two
        formats in one concat breaks the AAC). -> the joined file's path, None when it failed (the live part alone is kept then)."""
        base = part[:-5]
        live_ts, lst, out = base + ".live.ts", base + ".list", base + ".join"
        try:
            rc = self._run(["ffmpeg", "-v", "error", "-i", part, "-c", "copy", "-f", "mpegts", "-y", live_ts])
            if rc == 0:
                with open(lst, "w") as f:
                    for p in pre + [live_ts]:
                        f.write("file '" + p.replace("'", "'\\''") + "'\n")
                rc = self._run(["ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-bsf:a", "aac_adtstoasc",
                                "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "-y", out])
            if rc == 0 and os.path.getsize(out) > 20000:
                return out
            self.log(f"clip: pre-roll join failed (code {rc}); keeping the live part only")
        except OSError as e:
            self.log(f"clip: pre-roll join failed ({type(e).__name__}); keeping the live part only")
        finally:
            self._drop([live_ts, lst])
        self._drop([out])
        return None


# ---------------------------------------------------------------- the service
def _iso(t):
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else ""


class Dogcam:
    def __init__(self, ha, recorder=None, clock=time.time, log=log, notify=None):
        """ha(path, data=None) -> parsed JSON (REST to Home Assistant). notify(title, message) sends the phone alert."""
        self.ha, self.clock, self.log = ha, clock, log
        self.sessions, self.privacy = Sessions(), PrivacyAuto()
        self.recorder = recorder
        self.notify = notify
        self.lock = threading.Lock()
        self.paused = False
        self.pet = False
        self.last_seen = 0.0
        self.camera_state = "unknown"
        self.phone = None
        self.last_notify = 0.0
        self.retry_at = 0.0         # a clip that could not start is tried again then
        self.bark_until = 0.0       # a bark clip records until then
        self.phones = {}            # AWAY_PHONES entity -> its last Wi-Fi reading
        self.ws_up = False
        self.load()

    # state kept across restarts: only the pause switch and when the dog was last seen
    def load(self):
        try:
            with open(STATE) as f:
                d = json.load(f)
            self.paused, self.last_seen = bool(d.get("paused")), float(d.get("last_seen") or 0)
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        try:
            os.makedirs(os.path.dirname(STATE), exist_ok=True)
            with open(STATE + ".tmp", "w") as f:
                json.dump({"paused": self.paused, "last_seen": self.last_seen}, f)
            os.replace(STATE + ".tmp", STATE)
        except OSError:
            pass

    def on_state(self, entity, state):
        """One reading from Home Assistant (at start-up and on every change)."""
        now = self.clock()
        with self.lock:
            if entity in AWAY_PHONES:
                self.phones[entity] = state
            if entity == ENT["pet"]:
                was, self.pet = self.pet, state == "on"
                if self.pet or was:
                    self.last_seen = now
                    if was != self.pet:
                        self.save()
            if entity in (ENT["pet"], ENT["person"]):       # "unavailable" (the lens cover closed) is off too, or the session never ends
                kind = "pet" if entity == ENT["pet"] else "person"
                for ev in self.sessions.feed(kind, state == "on", now):
                    self._started(ev[1], now)
            elif entity == ENT["camera"]:
                self.camera_state = state
            elif entity == ENT["phone"]:
                self.phone = state
                move = self.privacy.update(state)
                if move:
                    self._privacy(move)

    def _started(self, kind, now):
        if self.paused:
            return
        if self.recorder is not None and not self.recorder.recording():
            self._record(kind, now)
        if (kind in NOTIFY_KINDS and self.notify is not None and presence(self.phone) == "away"
                and now - self.last_notify >= NOTIFY_GAP_S):
            self.last_notify = now
            try:
                self.notify("The dog is in view" if kind == "pet" else "Someone is in view",
                            f"Seen at {time.strftime('%-I:%M %p', time.localtime(now))}. Tap to open the camera.")
            except Exception as e:      # noqa: BLE001
                self.log(f"notify: {type(e).__name__}")

    def _record(self, kind, now):
        self.retry_at = now + RETRY_S
        try:
            self.recorder.start(kind)
        except Exception as e:      # noqa: BLE001  a clip that cannot start must not stop the service
            self.log(f"clip: could not start ({type(e).__name__}: {e})")

    def _privacy(self, move):
        try:
            self.ha(f"/api/services/switch/turn_{move}", {"entity_id": ENT["privacy"]})
            self.log(f"privacy mode {move} (the phone {'joined' if move == 'on' else 'left'} the home Wi-Fi)")
        except Exception as e:          # noqa: BLE001
            self.log(f"privacy mode {move} failed ({type(e).__name__})")

    def bark_clip(self):
        """The bark alert (echo_bark) asks for a clip of what it heard: the pre-roll (~26-28 s before) plus BARK_TAIL_S from now.
        -> the clip's name under CLIPS ("2026-12-17/131500-bark.mp4", saved when it ends) or None (watching paused, no recorder).
        A recording already running is extended and its name returned."""
        now = self.clock()
        with self.lock:
            if self.paused or self.recorder is None or not self.all_away():
                return None
            if not self.recorder.recording():
                try:
                    if not self.recorder.start("bark", pre_n=PREROLL_TAKE_BARK):
                        return None
                except Exception as e:      # noqa: BLE001  the alert still goes out, with a link to the live camera
                    self.log(f"clip: could not start ({type(e).__name__}: {e})")
                    return None
            if self.recorder.kind == "bark":
                self.bark_until = max(self.bark_until, now + BARK_TAIL_S)
            return os.path.relpath(self.recorder.final, self.recorder.folder) if self.recorder.final else None

    def tick(self):
        """Once a second: end a finished session or bark clip, stop a recording that ended on its own."""
        now = self.clock()
        with self.lock:
            ended, rec = self.sessions.tick(now), self.recorder
            if rec is None:
                return
            over = now >= self.bark_until if rec.kind == "bark" else bool(ended)     # a bark clip has its own end
            if over:
                rec.finish()
            if rec.proc is not None and not rec.recording():
                rec.finish()                  # ffmpeg ended (the length cap, or the stream dropped)
                self.retry_at = now
            if self.sessions.active is not None and not self.paused and rec.proc is None and now >= self.retry_at:
                self._record(self.sessions.active["kind"], now)      # still in a session: a new clip carries on

    def all_away(self):
        """Every phone in AWAY_PHONES is clearly off the home Wi-Fi (one not heard from yet counts as home)."""
        return all(presence(self.phones.get(p)) == "away" for p in AWAY_PHONES)

    def camera_ready(self):
        """True when a pre-roll stream is worth opening: watching is on, nobody's phone is home, and the camera is not asleep (privacy)."""
        return not self.paused and self.all_away() and self.camera_state != "unavailable"

    def set_paused(self, on):
        with self.lock:
            self.paused = bool(on)
            self.save()
            self.retry_at = 0.0
            if self.paused and self.recorder is not None:
                self.recorder.finish()

    def status(self):
        now = self.clock()
        with self.lock:
            return {"paused": self.paused, "camera_ok": self.camera_state not in ("unavailable", "unknown"), "dark": False,
                    "now": _iso(now), "state": {"dog_visible": self.pet, "activity": "", "region": "", "last_seen": _iso(self.last_seen)},
                    "bed": {}, "regions": {}, "recording": bool(self.recorder and self.recorder.recording())}

    def health(self):
        with self.lock:
            free = None
            try:
                st = os.statvfs(os.path.dirname(CLIPS.rstrip("/")) or "/")
                free = round(st.f_bavail * st.f_frsize / 1024 ** 3, 1)
            except OSError:
                pass
            return {"ok": self.ws_up and self.camera_state not in ("unavailable",), "ws": self.ws_up, "camera": self.camera_state,
                    "paused": self.paused, "all_away": self.all_away(), "recording": bool(self.recorder and self.recorder.recording()), "free_gb": free}


# ---------------------------------------------------------------- Home Assistant and HTTP glue
def make_ha():
    import pr_home

    def ha(path, data=None, timeout=10):
        req = urllib.request.Request(HA_URL + path, data=None if data is None else json.dumps(data).encode(),
                                     headers={"Authorization": "Bearer " + pr_home.ha_token(), "Content-Type": "application/json"},
                                     method="GET" if data is None else "POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    return ha


def make_handler(dc):
    class H(BaseHTTPRequestHandler):
        server_version = "dog-camera"

        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _from_a_website(self):
            """Answers 403 when a browser may have sent this. Our programs send no Origin and ask for a loopback address;
            a website's POST has an Origin, and one that points its own name at this computer shows it in Host."""
            try:
                host = urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname
            except ValueError:
                host = None
            if "Origin" not in self.headers and host in ("127.0.0.1", "localhost", "::1"):
                return False
            self._send(403, {"error": "only for programs on this computer"})
            return True

        def do_GET(self):
            if self._from_a_website():
                return None
            if self.path == "/status":
                return self._send(200, dc.status())
            if self.path == "/health":
                return self._send(200, dc.health())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self._from_a_website():
                return None
            if self.path == "/watch":
                try:
                    d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    return self._send(400, {"error": "bad body"})
                if not isinstance(d.get("on"), bool):
                    return self._send(400, {"error": "on must be true or false"})
                dc.set_paused(not d["on"])
                return self._send(200, {"paused": dc.paused})
            if self.path == "/clip":                # the bark alert's clip (localhost only, like /watch)
                name = dc.bark_clip()
                return self._send(200, {"name": name}) if name else self._send(409, {"error": "not recording (watching paused?)"})
            self._send(404, {"error": "not found"})
    return H


def watch_events(dc, stop):
    """Home Assistant -> Dogcam: the starting values, then every change of the sensors we use. Reconnects with a pause."""
    import pr_home
    import pr_ha
    entities = list(dict.fromkeys([ENT[k] for k in ("pet", "person", "camera", "phone")] + list(AWAY_PHONES)))
    while not stop.is_set():
        ws = None
        try:
            for e in entities:
                try:
                    dc.on_state(e, dc.ha(f"/api/states/{e}").get("state"))
                except Exception:        # noqa: BLE001  an entity that is missing now is read when it changes
                    pass
            ws = pr_ha.WS(timeout=30)
            if ws.recv().get("type") != "auth_required":
                raise OSError("unexpected greeting")
            ws.send({"type": "auth", "access_token": pr_home.ha_token()})
            if ws.recv().get("type") != "auth_ok":
                raise OSError("Home Assistant refused the token")
            ws.send({"id": 1, "type": "subscribe_trigger", "trigger": {"platform": "state", "entity_id": entities}})
            dc.ws_up = True
            log("watching the camera's detections")
            while not stop.is_set():
                try:
                    msg = ws.recv()
                except OSError as e:
                    if "timed out" in str(e):
                        ws.send({"id": 2, "type": "ping"})      # idle: check the line is alive
                        continue
                    raise
                tr = ((msg.get("event") or {}).get("variables") or {}).get("trigger") or {}
                if tr.get("entity_id") and (tr.get("to_state") or {}).get("state") is not None:
                    dc.on_state(tr["entity_id"], tr["to_state"]["state"])
        except Exception as e:           # noqa: BLE001
            log(f"Home Assistant link lost ({type(e).__name__}: {e}); retrying in 10 s")
        finally:
            dc.ws_up = False
            if ws:
                ws.close()
        stop.wait(10)


def main():
    if not enabled():
        log("DOGCAM=off: not running")
        return
    import pr_home
    import pr_ha
    ha = make_ha()

    def address():
        tok = pr_home.ha_token()
        url = pr_ha.GO2RTC_RTSP + pr_ha.go2rtc_name(ENT["camera"], tok)
        if pr_ha.rtsp_status(url) == 404:
            pr_ha.go2rtc_register(ENT["camera"], tok)
        if pr_ha.rtsp_status(url) != 200:
            raise OSError("go2rtc does not have the camera")
        return url

    def notify(title, message):
        ha(f"/api/services/notify/{NOTIFY}", {"title": title, "message": message, "data": {"clickAction": CAMERA_URL, "tag": "dogcam"}})
    os.umask(0o077)
    preroll = None
    dc_ref = []                     # the Dogcam is made after the pre-roll; the pre-roll asks it whether the camera is awake
    if preroll_enabled():
        preroll = PreRoll(address, active_fn=lambda: bool(dc_ref) and dc_ref[0].camera_ready())
        try:
            preroll.start()
        except OSError as e:
            log(f"preroll: not started ({type(e).__name__}: {e}); clips start at the detection")
            preroll = None
    dc = Dogcam(ha, Recorder(address, preroll=preroll), notify=notify)
    dc_ref.append(dc)
    stop = threading.Event()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), make_handler(dc))
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    threading.Thread(target=watch_events, args=(dc, stop), daemon=True, name="ha-events").start()
    log(f"dog-camera up on 127.0.0.1:{PORT}; clips in {CLIPS}")
    last_prune = 0.0
    try:
        while not stop.is_set():
            dc.tick()
            if time.time() - last_prune > 3600:
                last_prune = time.time()
                try:
                    gone = prune(CLIPS, time.time())
                    if gone:
                        log(f"retention: removed {len(gone)} old clip(s)")
                except OSError as e:
                    log(f"retention: {type(e).__name__}")
            stop.wait(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if dc.recorder is not None:
            dc.recorder.finish()
        if preroll is not None:
            preroll.stop()


if __name__ == "__main__":
    main()
