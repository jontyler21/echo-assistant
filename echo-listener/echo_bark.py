#!/usr/bin/env python3
"""Bark alerts: when the owner's phone is off the home Wi-Fi, listen to the Echo mic for dog sounds and send one
phone notification with a link to a video clip of it (dog-camera, 2026-12-17) or else to the live camera. Audio goes
only to a local sandboxed process. The one thing kept
is the last ~10 s before each alert, saved on this computer so the alert can be checked (newest 20 only).
At home nothing is analysed. ECHO_BARK=off turns it off.
"""
from __future__ import annotations

import json
import os
import queue
import re
import select
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import wave
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.environ.get("ECHO_BARK_PYTHON", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "venvs", "bark", "bin", "python"))
CMD = ["bwrap", "--unshare-net", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
       "--tmpfs", "/tmp", "--", PYTHON, "-u", os.path.join(HERE, "echo_bark_worker.py")]
BLOCK = 15600 * 2
WIFI_SENSOR = os.environ.get("ECHO_BARK_SENSOR", "sensor.phone_wi_fi_connection")
HOME_SSID = os.environ.get("ECHO_BARK_HOME_SSID", "HomeWifi")
NOTIFY = os.environ.get("ECHO_BARK_NOTIFY", "mobile_app_phone")
CAMERA_URL = os.environ.get("ECHO_BARK_URL", "https://echo-host.example.ts.net:8443/#dogcam")
DOGCAM = os.environ.get("ECHO_BARK_DOGCAM", "http://127.0.0.1:5191")    # dog-camera: POST /clip saves a video clip of the barking
SCORE = 0.4       # a block counts as a dog sound (starting guesses; tune from the log)
HITS = 5           # this many such blocks ...
SPAN_S = 60        # ... within this long
KIND = 0.4         # a block is called a bark or a whine only if that score reaches this
TITLES = {"bark": "The dog is barking", "whine": "The dog is whining", None: "The dog is making noise"}
QUIET_S = 600      # at most one notification per this long, except:
BARK_BREAK = 3     # after a whine alert, this many bark seconds within SPAN_S send a barking alert anyway
CLIP_DIR = os.environ.get("ECHO_BARK_CLIPS", os.path.expanduser("~/.local/state/echo-bark-clips"))
CLIP_BLOCKS = 10   # saved with an alert: this many blocks, just under 1 s each
KEEP_CLIPS = 20    # older clips are removed


def enabled():
    return os.environ.get("ECHO_BARK", "on").lower() not in ("off", "0", "false", "no")


def save_clip(pcm, folder):
    """Write 16 kHz mono PCM as a private WAV and drop all but the newest KEEP_CLIPS; returns the file name."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    name = time.strftime("bark-%Y%m%d-%H%M%S.wav")
    fd = os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    clips = sorted(n for n in os.listdir(folder) if n.startswith("bark-") and n.endswith(".wav"))
    for old in clips[:-KEEP_CLIPS]:
        os.remove(os.path.join(folder, old))
    return name


def request_video_clip(base=DOGCAM, timeout=3):
    """Ask dog-camera for a video clip of the barking (the alert should show the event). -> its name under the
    clips folder ("2026-12-17/131500-bark.mp4", saved about 30 s later) or None when it cannot record."""
    req = urllib.request.Request(base + "/clip", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            name = json.load(r).get("name")
    except (OSError, ValueError):
        return None
    return name if isinstance(name, str) and re.fullmatch(r"\d{4}-\d\d-\d\d/\d{6}-(?:bark|pet|person)\.mp4", name) else None


def kind_of(bark, whine):
    """ "bark", "whine", or None when neither stands out."""
    if max(bark, whine) < KIND:
        return None
    return "whine" if whine > bark else "bark"


def is_away(state):
    """Only a reading that clearly says "not on the home Wi-Fi" counts. A missing sensor does not."""
    return state not in (None, "", "unknown", "unavailable", HOME_SSID)


class Scorer:
    ZERO = (0.0, 0.0, 0.0)

    def __init__(self, cmd=None, log=lambda m: None):
        self.cmd, self.log, self.proc = cmd or CMD, log, None

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None

    @staticmethod
    def _parse(line):
        got = json.loads(line)
        return float(got["dog"]), float(got["bark"]), float(got["whine"])

    def __call__(self, block):
        try:
            if self.proc is None or self.proc.poll() is not None:
                self.close()
                self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, bufsize=0)
            self.proc.stdin.write(block)
            line, end = b"", time.monotonic() + 15
            while not line.endswith(b"\n"):
                left = end - time.monotonic()
                if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                    raise TimeoutError
                chunk = os.read(self.proc.stdout.fileno(), 4096)
                if not chunk:
                    raise EOFError
                line += chunk
            return self._parse(line)
        except (OSError, ValueError, KeyError, EOFError) as e:
            self.log(f"bark scorer: {type(e).__name__}")
            self.close()
            return self.ZERO


class BarkWatch:
    def __init__(self, ha, score=None, log=lambda m: None, clock=time.monotonic, video_clip=None):
        """video_clip() -> a dog-camera clip name or None (the listener passes request_video_clip; None keeps the live-camera link)."""
        self.ha, self.log, self.clock = ha, log, clock
        self.video_clip = video_clip
        self.score = score or Scorer(log=log)
        self.armed = False
        self.buf = bytearray()
        self.hits = deque()
        self.recent = deque(maxlen=CLIP_BLOCKS)
        self.last_alert = None
        self.last_kind = None
        self.q = queue.Queue(maxsize=3)
        self.thread = None

    def refresh(self):
        """Read the phone's Wi-Fi sensor (call about once a minute, off the event loop)."""
        try:
            away = is_away((self.ha.state(WIFI_SENSOR) or {}).get("state"))
        except Exception as e:    # Home Assistant down: stay as we were
            self.log(f"bark watch: phone state unreadable ({type(e).__name__})")
            return self.armed
        if away != self.armed:
            self.log("bark watch: " + ("on (phone is off the home Wi-Fi)" if away else "off (phone is home)"))
            self.armed = away
            self.buf.clear()
            self.hits.clear()
            self.recent.clear()
        return away

    def feed(self, chunk):
        """Mic audio from the listener's pump: must return at once."""
        if not self.armed:
            return
        self.buf += chunk
        while len(self.buf) >= BLOCK:
            block = bytes(self.buf[:BLOCK])
            del self.buf[:BLOCK]
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="bark-watch", daemon=True)
                self.thread.start()
            try:
                self.q.put_nowait(block)
            except queue.Full:
                pass

    def _run(self):
        while True:
            try:
                self.heard(self.q.get())
            except Exception as e:
                self.log(f"bark watch: {type(e).__name__}")

    def heard(self, block):
        s, bark, whine = self.score(block)
        if not self.armed:
            return
        self.recent.append(block)
        if s < SCORE:
            return
        now = self.clock()
        self.hits.append((now, kind_of(bark, whine)))
        while self.hits and now - self.hits[0][0] > SPAN_S:
            self.hits.popleft()
        self.log(f"bark watch: dog sound {s:.2f} bark {bark:.2f} whine {whine:.2f} ({len(self.hits)}/{HITS})")
        if self.last_alert is None or now - self.last_alert >= QUIET_S:
            if len(self.hits) < HITS:
                return
            kind = self.main_kind()
        else:
            barks = sum(k == "bark" and t > self.last_alert for t, k in self.hits)
            if self.last_kind != "whine" or barks < BARK_BREAK:
                return
            kind = "bark"
        if self.refresh():    # check again: no alert to a phone that just got home
            self.keep_clip()
            self.alert(kind)
            self.last_alert, self.last_kind = now, kind

    def keep_clip(self):
        pcm = b"".join(self.recent)
        if not pcm:
            return
        try:
            self.log(f"bark watch: saved {save_clip(pcm, CLIP_DIR)}")
        except OSError as e:    # a full disk must not stop the alert
            self.log(f"bark watch: clip not saved ({type(e).__name__})")

    def main_kind(self):
        kinds = [k for _t, k in self.hits]
        barks, whines = kinds.count("bark"), kinds.count("whine")
        return None if barks == whines else "bark" if barks > whines else "whine"

    def alert(self, kind=None):
        name = None
        if self.video_clip is not None:
            try:
                name = self.video_clip()
            except Exception as e:      # the alert goes out either way, with the live-camera link
                self.log(f"bark watch: video clip not requested ({type(e).__name__})")
        url = CAMERA_URL.split("#")[0] + "#clip=" + urllib.parse.quote(name, safe="/") if name else CAMERA_URL
        self.log(f"bark watch: sending alert ({kind or 'unsure'}{', clip ' + name if name else ', no video clip'})")
        self.ha.service("notify", NOTIFY, {"title": TITLES[kind],
                                        "message": f"Heard at {time.strftime('%-I:%M %p')}. " +
                                                   ("Tap to watch it." if name else "Tap to open the camera."),
                                        "data": {"clickAction": url, "tag": "echo-bark"}})
