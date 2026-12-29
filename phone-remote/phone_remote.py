#!/usr/bin/env python3
"""phone-remote: a tiny tailnet-only remote for the Echo Show 5 setup (the owner's phone).

  * one-tap pause / play / next / previous / volume step (Spotify Web API wrappers from the
    listener: spotify_echo.py + spotify_host.py; adb media keys as the fallback)
  * push-to-talk: the phone sends 16 kHz PCM, this host transcribes it (Wyoming STT on
    127.0.0.1:10300), routes it like the listener (voice_commands + spotify_echo), and answers as text and, if asked, Kokoro speech

Listens on 127.0.0.1 only; tailscale serve (HTTPS, tailnet only) is the only way in from the
phone. No Home Assistant token is read. No audio or camera frame is stored. Stdlib only.

  phone_remote.py init        create the token (once)
  phone_remote.py pair        show the pairing link as a QR code (contains the token: your eyes only)
  phone_remote.py rotate      new token: every paired phone is signed out
  phone_remote.py serve       run (systemd does this)
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pr_core as core  # noqa: E402
import pr_ha  # noqa: E402
import pr_home  # noqa: E402
import pr_tv  # noqa: E402

LISTENER_DIR = os.environ.get("PR_LISTENER_DIR", os.path.join(os.path.dirname(HERE), "echo-listener"))
VOICE_CMDS_DIR = os.environ.get("PR_VOICE_CMDS_DIR", LISTENER_DIR)
HOST = os.environ.get("PR_HOST", "127.0.0.1")
PORT = int(os.environ.get("PR_PORT", "5190"))
PUBLIC_ORIGIN = os.environ.get("PR_PUBLIC_ORIGIN", "https://echo-host.example.ts.net:8443").rstrip("/")
ALLOWED_USERS = {u.strip().lower() for u in os.environ.get("PR_ALLOWED_USERS", "").split(",") if u.strip()}
COOKIE_SECURE = os.environ.get("PR_COOKIE_SECURE", "1") != "0"
STUB = os.environ.get("PR_STUB", "") == "1"
BARK_CLIPS = os.environ.get("ECHO_BARK_CLIPS", os.path.expanduser("~/.local/state/echo-bark-clips"))
LIVE_SOCK = os.environ.get("ECHO_LIVE_SOCK",
                           os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "echo-live-audio.sock"))
BARK_CLIP_NAME = re.compile(r"bark-\d{8}-\d{6}\.wav")
BRIDGE = "http://127.0.0.1:5100"
DOGWATCH = "http://127.0.0.1:5180"
DOGCAM = os.environ.get("PR_DOGCAM", "http://127.0.0.1:5191")     # the dog-camera service (Reolink detections, clips, privacy)
CLIPS_DIR = os.path.expanduser(os.environ.get("DOGCAM_CLIPS", "~/.local/share/dog-clips"))
CLIP_NAME = re.compile(r"\d{4}-\d\d-\d\d/\d{6}-(?:pet|person|bark)\.mp4")     # bark: the bark alert's clip
# People tab: the people service (phones' locations, trails) and the local map files
PEOPLE = os.environ.get("PR_PEOPLE", "http://127.0.0.1:5193")
MAP_DIR = os.path.expanduser(os.environ.get("PR_MAP_DIR", os.path.join(HERE, "map")))
MAP_NAME = re.compile(r"area\.pmtiles|glyphs/Noto Sans (Regular|Medium|Italic)/\d+-\d+\.pbf|sprites/v4/dark(@2x)?\.(json|png)", re.ASCII)
MAP_TYPES = {".pmtiles": "application/octet-stream", ".pbf": "application/x-protobuf", ".json": "application/json", ".png": "image/png"}
PEOPLE_MEMBER = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
PEOPLE_DAY = re.compile(r"\d{4}-\d\d-\d\d", re.ASCII)
# Places (HA zones) go to this Home Assistant; in STUB mode only to a test's fake one (PR_PLACES_HA_URL), never the real HA
PLACES_HA = os.environ.get("PR_PLACES_HA_URL", "") if STUB else pr_home.HA_URL
CAM_PROXY = "http://127.0.0.1:2972"             # host camera proxy (on demand: no upstream unless asked)
CAMERA = CAM_PROXY + "/image"                   # one still per request
# live view size: "full" = the camera's native 1280x720 (sharp, about twice the data), "small" = the proxy's 640-wide copy
# (soft when stretched on a phone).
_cam_opts = (["size=small"] if os.environ.get("PR_CAM_SIZE", "full").strip().lower() == "small" else []) + \
            (["sharp=1"] if os.environ.get("PR_CAM_SHARP", "1").strip() != "0" else [])
# sharp=1: the proxy's unsharp-masked copy (the camera is fixed focus and soft). PR_CAM_SHARP=0 turns it off.
CAM_QS = ("?" + "&".join(_cam_opts)) if _cam_opts else ""
ECHO_SERIAL = os.environ.get("PR_ECHO_SERIAL") or os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555")
CAM_PKG = "com.github.digitallyrefined.androidipcamera"
CAM_SERVICE = CAM_PKG + "/.StreamingService"
CAM_ACTION = CAM_PKG + ".START_SERVER"
LOCKDOWN = os.environ.get("PR_LOCKDOWN", os.path.join(os.path.dirname(HERE), "lan-hardening", "echo-lockdown.sh"))
LIVE_RETRY = (0.5, 1.0, 2.0, 3.0, 3.0)           # pauses between reconnects to the proxy, about 10 s in all
CAM_SOURCE = os.environ.get("PR_CAMERA_SOURCE", "echo")   # "reolink": a Reolink, through Home Assistant
# live view = the Reolink MAIN stream (HD, 2880x1616). Rollback to the sub stream: PR_CAMERA_ENTITY=camera.camera_1_fluent
HA_CAMERA = os.environ.get("PR_CAMERA_ENTITY") or os.environ.get("PR_HA_CAMERA", "camera.living_room_clear")
HA_PTZ = os.environ.get("PR_HA_PTZ", "camera_1_ptz")   # button.<this>_left/_right/_up/_down/_stop, select.<this>_preset
HA_DEVICE = os.environ.get("PR_HA_DEVICE", "camera_1")   # entity ids of the Reolink in Home Assistant: select.<this>_day_night_mode
PTZ_DIRS = ("left", "right", "up", "down")
PTZ_TRACE_FLAG = os.path.join(os.path.expanduser(os.environ.get("PR_STATE_DIR") or "~/.local/state/phone-remote"), "ptz-trace")   # touch it to log every pan/tilt timing; delete it to stop


def ptz_trace():
    return os.path.exists(PTZ_TRACE_FLAG)


PTZ_HOLD_S = 0.7      # one move command lasts this long; the phone repeats it while a finger is down
SMOOTH_VIDEO = os.environ.get("PR_CAMERA_SMOOTH", "0") == "1"   # off until the live stream is proven: Home Assistant's own 2 fps view is used
HUB_IDLE_S = 45.0     # the shared reader runs this long after the last renewal (the page renews it every 20 s)
def _env_num(name, default, cast=int):
    try:
        v = cast(os.environ.get(name, default))
        return v if v > 0 else default
    except ValueError:
        return default
CAMERA_WIDTH = _env_num("PR_CAMERA_WIDTH", 1920)      # the reader scales the picture down to this width (never up), keeps the aspect
CAMERA_FPS = _env_num("PR_CAMERA_FPS", 15)            # and caps the rate here (the main stream is 20 fps)
CAMERA_QUALITY = _env_num("PR_CAMERA_QUALITY", 5)     # ffmpeg -q:v for the MJPEG (2 best .. 31 worst)
STREAM_FPS = CAMERA_FPS
STREAM_MAX_BACKLOG = 40   # frames (4 s) held at most while pacing; more is dropped from the front so the delay stays bounded
STREAM_RTSP_BACKLOG = 5   # go2rtc's RTSP arrives steadily, so at most 0.5 s is held
LIVE_FPS = float(CAMERA_FPS) if (CAM_SOURCE == "reolink" and SMOOTH_VIDEO) else 5.0                                  # the phone's live view: at most 5 frames a second
MAX_FRAME = 4_000_000
ART_PREFIX = "https://i.scdn.co/image/"         # Spotify's album-art host, the only image host the CSP allows
STT = ("127.0.0.1", int(os.environ.get("PR_STT_PORT", "10300")))
TTS = ("127.0.0.1", int(os.environ.get("PR_TTS_PORT", "10201")))
MQTT = ("127.0.0.1", 1883)
MAX_THREADS = 12
MAX_JSON = 4096
MAX_PCM = 16000 * 2 * 30        # 30 s of 16 kHz 16-bit mono
MIN_PCM = 16000 * 2 // 5        # 0.2 s
# intercom: the clip goes where the listener's replies go (HA serves /config/www; only
# claude_reply.wav there is writable by this user) and WallPanel plays it on the Echo's speaker
INTERCOM_WAV = os.environ.get("PR_INTERCOM_WAV") or os.path.join(os.path.expanduser(os.environ.get("ECHO_HA_CONFIG_DIR", "~/homeassistant")), "www", "claude_reply.wav")
INTERCOM_URL = os.environ.get("PR_INTERCOM_URL") or os.environ.get("ECHO_HA_LAN_URL", "http://192.0.2.20:8123").rstrip("/") + "/local/claude_reply.wav"
WALLPANEL_TOPIC = os.environ.get("ECHO_WALLPANEL_TOPIC", "wallpanel/mywallpanel") + "/command"


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


# ------------------------------------------------------------------ audit log (no secrets, no audio, no transcripts)
_audit_lock = threading.Lock()


def audit(client, action, ok=True, detail="", user=""):
    d = core.state_dir()
    path = os.path.join(d, "audit.jsonl")
    row = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "client": client, "user": user[:80],
           "action": action, "ok": bool(ok)}
    if detail:
        row["detail"] = str(detail)[:120]
    with _audit_lock:
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
                os.replace(path, path + ".1")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError as e:
            log(f"audit write failed: {type(e).__name__}")


# ------------------------------------------------------------------ Wyoming (sync)
def _wy_send(s, etype, data=None, payload=b""):
    hdr = {"type": etype, "data": data or {}}
    if payload:
        hdr["payload_length"] = len(payload)
    s.sendall(json.dumps(hdr).encode() + b"\n" + payload)


def _wy_recv(f):
    line = f.readline()
    if not line:
        raise ConnectionError("wyoming connection closed")
    hdr = json.loads(line)
    data = hdr.get("data") or {}
    if hdr.get("data_length"):
        data.update(json.loads(f.read(hdr["data_length"])))
    payload = f.read(hdr["payload_length"]) if hdr.get("payload_length") else b""
    return hdr.get("type"), data, payload


def transcribe(pcm: bytes) -> str:
    """16 kHz s16le mono in memory -> text (same calls as echo_listener.transcribe)."""
    fmt = {"rate": 16000, "width": 2, "channels": 1}
    with socket.create_connection(STT, 5) as s:
        s.settimeout(60)
        f = s.makefile("rb")
        _wy_send(s, "transcribe", {"language": "en"})
        _wy_send(s, "audio-start", fmt)
        for i in range(0, len(pcm), 8192):
            _wy_send(s, "audio-chunk", fmt, pcm[i:i + 8192])
        _wy_send(s, "audio-stop")
        while True:
            t, d, _ = _wy_recv(f)
            if t == "transcript":
                return (d.get("text") or "").strip()
            if t == "error":
                raise RuntimeError(d.get("text"))


def make_wav(pcm, rate, channels=1):
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16) +
            b"data" + struct.pack("<I", len(pcm)) + pcm)


def synthesize(text: str) -> bytes:
    with socket.create_connection(TTS, 5) as s:
        s.settimeout(30)
        f = s.makefile("rb")
        _wy_send(s, "synthesize", {"text": text})
        fmt, pcm = {}, []
        while True:
            t, d, p = _wy_recv(f)
            if t == "audio-start":
                fmt = d
            elif t == "audio-chunk":
                pcm.append(p)
            elif t == "audio-stop":
                break
            elif t == "error":
                raise RuntimeError(d.get("text"))
    return make_wav(b"".join(pcm), fmt.get("rate", 24000), fmt.get("channels", 1))


def mqtt_publish(topic: str, msg: str):
    """MQTT 3.1.1 CONNECT + QoS0 PUBLISH + DISCONNECT (local anonymous broker, as the listener does)."""
    def rl(n):
        out = b""
        while True:
            b, n = n % 128, n // 128
            out += bytes([b | (0x80 if n else 0)])
            if not n:
                return out

    def s(x):
        x = x.encode()
        return struct.pack(">H", len(x)) + x
    var = s("MQTT") + b"\x04\x02" + struct.pack(">H", 30) + s(f"phone-remote-{os.getpid()}")
    pub = s(topic) + msg.encode()
    with socket.create_connection(MQTT, 5) as k:
        k.sendall(b"\x10" + rl(len(var)) + var)
        ack = k.recv(4)
        if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
            raise RuntimeError("MQTT connack refused")
        k.sendall(b"\x30" + rl(len(pub)) + pub + b"\xe0\x00")


def zone_place(z, editable=True):
    """A Home Assistant zone as the page's place: {id, name, lat, lon, radius, editable}."""
    return {"id": z["id"], "name": z.get("name", ""), "lat": z.get("latitude"), "lon": z.get("longitude"),
            "radius": z.get("radius"), "editable": editable}


def places_ws():
    """host and port of PLACES_HA for the zone websocket calls; OSError when there is none (STUB mode without a fake HA)."""
    u = urllib.parse.urlsplit(PLACES_HA)
    if not u.hostname:
        raise OSError("no Home Assistant for places")
    return {"host": u.hostname, "port": u.port or 8123}


def home_place():
    """Home is not in zone/list: read it from the zone.home state (REST), never editable."""
    places_ws()
    req = urllib.request.Request(PLACES_HA + "/api/states/zone.home", headers={"Authorization": "Bearer " + pr_home.ha_token()})
    with urllib.request.urlopen(req, timeout=10) as r:
        at = json.loads(r.read(200_000)).get("attributes") or {}
    return {"id": "home", "name": at.get("friendly_name") or "Home", "lat": at.get("latitude"), "lon": at.get("longitude"),
            "radius": at.get("radius"), "editable": False}


def place_fields(d):
    """Validated (name, lat, lon, radius) from a request body, or None."""
    name, lat, lon, radius = d.get("name"), d.get("lat"), d.get("lon"), d.get("radius")
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not (1 <= len(name) <= 40 and name.isprintable()):
        return None
    for v, lim in ((lat, 90), (lon, 180)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > lim:
            return None
    if isinstance(radius, bool) or not isinstance(radius, int) or not 50 <= radius <= 1000:
        return None
    return name, float(lat), float(lon), radius


def http_json(url, payload=None, timeout=5.0):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000))


def list_clips(limit=30):
    """Saved clips, newest first: [{'name': '2026-12-13/101500-pet.mp4', 'kind', 'ts', 'size'}]."""
    out = []
    try:
        days = sorted(os.listdir(CLIPS_DIR), reverse=True)
    except OSError:
        return out
    for d in days:
        try:
            files = sorted(os.listdir(os.path.join(CLIPS_DIR, d)), reverse=True)
        except OSError:
            continue
        for f in files:
            name = f"{d}/{f}"
            if not CLIP_NAME.fullmatch(name):
                continue
            try:
                st = os.stat(os.path.join(CLIPS_DIR, name))
            except OSError:
                continue
            out.append({"name": name, "kind": f.rsplit("-", 1)[1][:-4], "ts": int(st.st_mtime), "size": st.st_size})
            if len(out) >= limit:
                return out
    return out


# ------------------------------------------------------------------ back ends
class Backends:
    ptz_supported = False       # only the Reolink source has pan and tilt
    night_supported = False     # ... and the night vision switch
    switches_supported = False  # ... and the privacy and follow switches
    warm_supported = False      # only the Reolink source keeps a shared reader

    def camera_warm(self):
        return None
    """Real back ends. Music goes through spotify_echo / spotify_host (official Web API on the
    Echo's own Connect device 'Echo Show 5'); adb media keys only when the Web API fails."""

    def __init__(self):
        for d in (VOICE_CMDS_DIR, LISTENER_DIR):     # listener's copy wins, as in the listener
            if d not in sys.path:
                sys.path.insert(1, d)
        import spotify_echo
        self.se = spotify_echo
        self._vol = None               # (level, monotonic) of our last set: Spotify reports lag
        self._lock = threading.Lock()  # one Spotify write at a time

    def _sh(self):
        return self.se._api()          # spotify_host aimed at 'Echo Show 5', or None

    # music
    def music(self, cmd: str) -> str:
        se, sh = self.se, self._sh()
        with self._lock:
            if cmd == "now":
                return self.now()["text"]
            if sh is not None:
                try:
                    fn = {"pause": sh.pause, "resume": sh.resume, "next": sh.next_track,
                          "previous": sh.previous_track}[cmd]
                    return fn()
                except sh.SpotifyError as e:
                    log(f"spotify web api {cmd}: {e}; trying the Echo's media keys")
            fn = {"pause": se.pause, "resume": se.resume, "next": se.next_track,
                  "previous": se.previous_track}[cmd]
            return fn()

    def play(self, query, raw) -> str:
        with self._lock:
            return self.se.play(query, raw)

    def spotify_pending(self):
        return bool(self.se.pending())

    def spotify_followup(self, text):
        return self.se.followup(text)

    def now(self) -> dict:
        sh = self._sh()
        if sh is None:
            return {"text": self.se.now_playing(), "queue": []}
        try:
            p = sh._api("GET", "/me/player") or {}
        except sh.SpotifyError as e:
            return {"text": str(e), "queue": []}
        item = p.get("item") or {}
        dev = p.get("device") or {}
        if not item:
            return {"text": "Nothing is playing.", "queue": [], "device": dev.get("name", "")}
        who = item.get("artists") or ([item["show"]] if item.get("show") else [])
        artists = ", ".join(a.get("name", "") for a in who)
        q = []
        try:
            for it in ((sh._api("GET", "/me/player/queue") or {}).get("queue") or [])[:5]:
                q.append(it.get("name", "") + (" - " + ", ".join(a.get("name", "") for a in it.get("artists") or [])
                                               if it.get("artists") else ""))
        except sh.SpotifyError:
            pass
        lvl = core.pct_to_level(dev["volume_percent"]) if dev.get("volume_percent") is not None else None
        imgs = [i for i in ((item.get("album") or {}).get("images") or [])
                if isinstance(i, dict) and str(i.get("url", "")).startswith(ART_PREFIX)]
        imgs.sort(key=lambda i: abs((i.get("width") or 300) - 300))
        return {"art": imgs[0]["url"] if imgs else "", "progress_ms": p.get("progress_ms"),
                "duration_ms": item.get("duration_ms"),
                "text": ("Playing " if p.get("is_playing") else "Paused on ") + item.get("name", "?")
                + (" by " + artists if artists else "") + ".",
                "title": item.get("name", ""), "artists": artists, "playing": bool(p.get("is_playing")),
                "echo_device": sh.DEVICE_NAME,
                "device": dev.get("name", ""), "level": lvl, "cap": core.volume_cap(), "queue": q}

    # hand-off: move playback to another Spotify Connect device (the phone, to watch video podcasts)
    def music_devices(self) -> dict:
        sh = self._sh()
        if sh is None:
            return {"devices": [], "reply": "Spotify is not set up."}
        js = sh._api("GET", "/me/player/devices") or {}
        return {"devices": [{"id": str(d["id"])[:80], "name": str(d.get("name", ""))[:60],
                             "type": str(d.get("type", ""))[:20], "active": bool(d.get("is_active")),
                             "echo": d.get("name") == sh.DEVICE_NAME}
                            for d in js.get("devices", []) if d.get("id") and not d.get("is_restricted")]}

    def music_transfer(self, device=None, to_echo=False):
        """-> (device name or None, reply). Only a device Spotify lists right now can be picked."""
        sh = self._sh()
        if sh is None:
            return None, "Spotify is not set up."
        devs = self.music_devices()["devices"]
        t = next((d for d in devs if (d["echo"] if to_echo else d["id"] == device)), None)
        if t is None:
            return None, ("The Echo's Spotify player is not online." if to_echo else
                          "That device is not online. Open Spotify on the phone, then try again.")
        with self._lock:
            sh._api("PUT", "/me/player", body={"device_ids": [t["id"]], "play": True})
        return t["name"], f"Playing on {t['name']}."

    # volume: Spotify Connect volume of the Echo's own device, 15 levels, capped
    def _read_level(self, sh):
        if self._vol and time.monotonic() - self._vol[1] < 4.0:
            return self._vol[0]
        for d in (sh._api("GET", "/me/player/devices") or {}).get("devices", []):
            if d.get("name") == sh.DEVICE_NAME and d.get("volume_percent") is not None:
                return core.pct_to_level(d["volume_percent"])
        return None

    def volume(self, direction, level=None) -> str:
        sh = self._sh()
        if sh is None:
            return "Spotify is not set up, so I left the volume alone."
        cap = core.volume_cap()
        with self._lock:
            try:
                cur = self._read_level(sh)
            except sh.SpotifyError:
                cur = None
            if direction == "set":
                target, why = core.set_target(level, cur, cap)
            else:
                target, why = core.step_target(direction, cur, cap)
            if target is None:
                return {"unknown": "I could not read the volume, so I left it alone.",
                        "cap": f"That is the limit, volume {cur}.", "floor": f"Volume {cur}."}[why]
            sh._api("PUT", "/me/player/volume", {"volume_percent": core.level_to_pct(target),
                                                 "device_id": sh.device_id()})
            self._vol = (target, time.monotonic())
        return f"Volume {target}." + (" That is the limit." if target >= cap else "")

    # intercom: the Echo's media volume over adb (the stream WallPanel and Spotify play on)
    def echo_volume_get(self):
        out = self._adb("dumpsys audio | grep -A6 '^- STREAM_MUSIC' | grep streamVolume", timeout=8).stdout
        m = re.search(r"streamVolume:(\d+)", out or "")
        return int(m.group(1)) if m else None

    def echo_volume_set(self, level) -> bool:
        level = max(0, min(15, int(level)))
        return self._adb("cmd", "media_session", "volume", "--stream", "3", "--set", str(level),
                         timeout=8).returncode == 0

    def listener_state(self) -> str:
        v = http_json(BRIDGE + "/api/voice_state?since=-1&wait=0", timeout=2.0)
        return str(v.get("state") or "unknown") if v.get("alive", True) else "unknown"

    def music_pause_echo(self) -> bool:
        """Pause Spotify only when it plays on the Echo itself; True when it was paused."""
        sh = self._sh()
        if sh is None:
            return False
        p = sh._api("GET", "/me/player") or {}
        if p.get("is_playing") and (p.get("device") or {}).get("name") == sh.DEVICE_NAME:
            self.music("pause")
            return True
        return False

    def music_resume_echo(self):
        self.music("resume")

    def intercom_play(self, wav: bytes):
        with open(INTERCOM_WAV, "wb") as f:
            f.write(wav)
        mqtt_publish(WALLPANEL_TOPIC, json.dumps({"audio": f"{INTERCOM_URL}?t={time.time():.3f}"}))

    def intercom_cleanup(self, wav: bytes):
        """Overwrite our clip with 0.1 s of silence, unless the listener has written a reply since."""
        try:
            with open(INTERCOM_WAV, "rb") as f:
                if f.read() != wav:
                    return
            with open(INTERCOM_WAV, "wb") as f:
                f.write(make_wav(b"\0\0" * 1600, 16000))
        except OSError:
            pass

    def dog_status(self):
        try:
            return http_json(DOGWATCH + "/status", None, 4)
        except Exception:
            return None

    def dog_switch(self, on):
        mqtt_publish("dogwatch/switch/analysis/set", "ON" if on else "OFF")

    # request-only camera: the Echo's camera app runs only while a phone grant is live
    @staticmethod
    def _adb(*args, timeout=20):
        return subprocess.run(["adb", "-s", ECHO_SERIAL, "shell", *args], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)

    def camera_start(self) -> bool:
        """Firewall first (idempotent; refuse to start without it), then the root service start
        (the only start that gets Android 11's camera access for a background service)."""
        r = subprocess.run(["bash", LOCKDOWN], capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            log(f"camera: Echo firewall not confirmed (exit {r.returncode}); not starting")
            return False
        r = self._adb("am", "start-foreground-service", "-n", CAM_SERVICE, "-a", CAM_ACTION)
        return r.returncode == 0 and "Error" not in (r.stdout + r.stderr)

    def camera_stop(self) -> bool:
        """Force-stop the app; True only when its process is gone."""
        self._adb("am", "force-stop", CAM_PKG)
        r = self._adb("pidof", CAM_PKG)
        return not r.stdout.strip()

    def camera_ready(self) -> bool:
        with urllib.request.urlopen(CAM_PROXY + "/image" + CAM_QS, timeout=12) as r:
            return r.status == 200

    def camera_frames(self):
        """JPEGs from the proxy's MJPEG stream (1280 wide, or 640 with PR_CAM_SIZE=small), until the caller stops reading."""
        with urllib.request.urlopen(CAM_PROXY + "/stream" + (CAM_QS + "&" if CAM_QS else "?") + f"fps={LIVE_FPS:g}", timeout=15) as r:
            while True:
                n = None
                while True:
                    line = r.readline(200)
                    if not line:
                        return
                    line = line.strip()
                    if not line and n is not None:
                        break
                    if line.lower().startswith(b"content-length:"):
                        n = int(line.split(b":", 1)[1])
                if not 0 < n <= MAX_FRAME:
                    return
                data = r.read(n)
                if len(data) < n:
                    return
                yield data

    def camera_off(self) -> bool:
        """True when the proxy says the camera is off (its /health carries camera=off, also on a 503)."""
        try:
            with urllib.request.urlopen(CAM_PROXY + "/health", timeout=4) as r:
                body = r.read(4096)
        except urllib.error.HTTPError as e:
            body = e.read(4096)
        except OSError:
            return False                      # proxy itself unreachable: not proof the camera is off
        try:
            return json.loads(body).get("camera") == "off"
        except ValueError:
            return False

    def camera_frame(self) -> bytes:
        """One JPEG from the local camera proxy, in memory only."""
        with urllib.request.urlopen(CAMERA, timeout=6) as r:
            if not (r.headers.get("Content-Type") or "").startswith("image/jpeg"):
                raise ValueError("camera sent no JPEG")
            data = r.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME or not data.startswith(b"\xff\xd8"):
            raise ValueError("bad camera frame")
        return data

    transcribe = staticmethod(transcribe)
    synthesize = staticmethod(synthesize)


def mjpeg_frames(r):
    """JPEGs from a multipart MJPEG response (parts carry Content-Length), until the caller stops reading."""
    while True:
        n = None
        while True:
            line = r.readline(200)
            if not line:
                return
            line = line.strip()
            if not line and n is not None:
                break
            if line.lower().startswith(b"content-length:"):
                n = int(line.split(b":", 1)[1])
        if not 0 < n <= MAX_FRAME:
            return
        data = r.read(n)
        if len(data) < n:
            return
        yield data


class ReolinkBackends(Backends):
    """The camera is a Reolink, reached through Home Assistant (its own login lives there, not here). The lens
    is always on, so there is no app to start or stop; the phone remote's confirm and 90 s grant still decide who may look. Sound
    and the dog detection stay on the Echo."""
    ptz_supported = True
    ptz_speed_ok = True       # cleared the first time Home Assistant says the direction buttons take no speed

    @staticmethod
    def _ha(path, data=None, timeout=15):
        req = urllib.request.Request(pr_home.HA_URL + path, data=None if data is None else json.dumps(data).encode(),
                                     headers={"Authorization": "Bearer " + pr_home.ha_token(), "Content-Type": "application/json"},
                                     method="GET" if data is None else "POST")
        return urllib.request.urlopen(req, timeout=timeout)

    HLS_FRESH_S = 20.0
    _hls = None               # (address, when): Home Assistant's live stream address, reused while it is fresh
    _rtsp = None              # go2rtc's RTSP address once it has answered

    def _rtsp_address(self):
        """Home Assistant's go2rtc re-stream (RTSP on 127.0.0.1, no login of ours): steady 10 fps, about 3 s behind live against
        8-18 s for HLS. HA adds the camera to go2rtc lazily; if it is missing, one WebRTC offer through HA's API adds it."""
        if self._rtsp:
            return self._rtsp
        tok = pr_home.ha_token()
        url = pr_ha.GO2RTC_RTSP + pr_ha.go2rtc_name(HA_CAMERA, tok)
        if pr_ha.rtsp_status(url) == 404:
            pr_ha.go2rtc_register(HA_CAMERA, tok)
        status = pr_ha.rtsp_status(url)
        if status != 200:
            raise OSError(f"go2rtc answered {status}")
        self._rtsp = url
        return url

    def _stream_address(self):
        now = time.monotonic()
        if self._hls and now - self._hls[1] < self.HLS_FRESH_S:
            return self._hls[0]
        url = pr_ha.hls_url(HA_CAMERA, pr_home.ha_token())
        self._hls = (url, now)
        return url

    warm_supported = True
    _hub = None

    def _get_hub(self):
        if self._hub is None:
            self._hub = pr_ha.FrameHub(self._open_reader, idle_s=HUB_IDLE_S, log=log, on_end=lambda: setattr(self, "_rtsp", None))
        return self._hub

    def _open_reader(self):
        """The one reader the hub keeps: go2rtc's RTSP (steady), or else Home Assistant's HLS (bursty, a few seconds behind)."""
        try:
            url = self._rtsp_address()
            return pr_ha.FfmpegFrames(url, fps=STREAM_FPS, cmd=pr_ha.rtsp_cmd(url, STREAM_FPS, CAMERA_QUALITY, CAMERA_WIDTH), depth=STREAM_RTSP_BACKLOG)
        except (OSError, ValueError, KeyError) as e:
            self._rtsp = None
            log(f"camera: go2rtc stream unavailable ({type(e).__name__}); HLS")
            return pr_ha.FfmpegFrames(self._stream_address(), fps=STREAM_FPS, quality=CAMERA_QUALITY, width=CAMERA_WIDTH)

    def camera_warm(self):
        """The open remote asks every 20 s: keep the shared reader running, so a viewer who opens the Dog tab gets video at once."""
        if SMOOTH_VIDEO:
            self._get_hub().keep()

    def camera_start(self) -> bool:
        """No app to start; the shared reader is started (or kept) so the first pictures come from it."""
        self.camera_warm()
        return True

    def camera_stop(self) -> bool:
        return True

    def camera_off(self) -> bool:
        return True               # nothing of ours to switch off: the grant is the only gate

    def camera_ready(self) -> bool:
        with self._ha(f"/api/camera_proxy/{HA_CAMERA}", timeout=12) as r:
            return r.status == 200

    def camera_frames(self):
        """Smooth video from the shared reader (see pr_ha.FrameHub): the held frame at once, then each new one. While the reader has no
        frame yet (it was not running), stills from the camera keep the picture moving; if smooth frames stop, the view ends so the
        viewer reconnects."""
        if not SMOOTH_VIDEO:
            with self._ha(f"/api/camera_proxy_stream/{HA_CAMERA}", timeout=15) as r:
                yield from mjpeg_frames(r)
            return
        hub = self._get_hub()
        seq, smooth, stills_logged = -1, False, False
        while True:
            hub.keep()                                                   # a viewer keeps the reader going
            frame, seq = hub.wait_frame(seq, 2.0 if smooth else 0.05)
            if frame is not None:
                if not smooth:
                    log("camera: smooth video from the shared reader")
                smooth = True
                yield frame
                continue
            if smooth:
                log("camera: the live stream stopped")
                return                                                   # the viewer reconnects
            if not stills_logged:
                stills_logged = True
                log("camera: no frame from the shared reader yet, using stills")
            yield self.camera_frame()                                    # not smooth yet: a still (the request takes about half a second)

    def camera_frame(self) -> bytes:
        with self._ha(f"/api/camera_proxy/{HA_CAMERA}", timeout=12) as r:
            data = r.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME or not data.startswith(b"\xff\xd8"):
            raise ValueError("bad camera frame")
        return data

    def ptz(self, action, speed=None):
        """A direction button press, or with a speed (joystick) Home Assistant's reolink.ptz_move on that direction's button."""
        if action not in PTZ_DIRS + ("stop",):
            raise ValueError("bad pan/tilt action")
        t_in = time.monotonic()
        try:
            return self._ptz(action, speed)
        finally:
            if ptz_trace():
                log(f"ptz trace: {action} speed={speed} took {(time.monotonic() - t_in) * 1000:.0f} ms in Home Assistant")

    def _ptz(self, action, speed=None):
        if speed is not None and action != "stop" and (isinstance(speed, bool) or not isinstance(speed, int) or not 1 <= speed <= 64):
            raise ValueError("bad pan/tilt speed")
        if speed is not None and action != "stop" and self.ptz_speed_ok:
            try:
                self._ha("/api/services/reolink/ptz_move", {"entity_id": f"button.{HA_PTZ}_{action}", "speed": speed}, timeout=8).close()
                return
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                # 2026-12-17: this camera's direction buttons do not take a speed ("does not support action reolink.ptz_move"):
                # remember it and use the plain button, which moves at the camera's own speed
                ReolinkBackends.ptz_speed_ok = False
                log("ptz: this camera takes no move speed through Home Assistant; using the plain direction buttons")
        self._ha("/api/services/button/press", {"entity_id": f"button.{HA_PTZ}_{action}"}, timeout=8).close()

    def ptz_presets(self):
        with self._ha(f"/api/states/select.{HA_PTZ}_preset", timeout=6) as r:
            return list(json.load(r).get("attributes", {}).get("options") or [])

    webrtc_supported = True    # 2026-12-17: the live view tries WebRTC through Home Assistant's go2rtc first (pr_ha.RtcSession)

    def webrtc(self, offer, alive):
        return pr_ha.RtcSession(HA_CAMERA, pr_home.ha_token(), offer, alive)

    switches_supported = True
    SWITCHES = {"privacy": "privacy_mode", "follow": "auto_tracking"}

    def dog_status(self):
        try:
            return http_json(DOGCAM + "/status", None, 4)
        except Exception:        # noqa: BLE001
            return None

    def dog_switch(self, on):
        http_json(DOGCAM + "/watch", {"on": bool(on)}, 4)

    def switches_get(self):
        out = {}
        for key, ent in self.SWITCHES.items():
            with self._ha(f"/api/states/switch.{HA_DEVICE}_{ent}", timeout=6) as r:
                out[key] = json.load(r).get("state") == "on"
        return out

    def switch_set(self, name, on):
        if name not in self.SWITCHES:
            raise ValueError("unknown switch")
        self._ha(f"/api/services/switch/turn_{'on' if on else 'off'}", {"entity_id": f"switch.{HA_DEVICE}_{self.SWITCHES[name]}"}, timeout=8).close()

    night_supported = True

    def night_get(self):
        """{'mode': 'auto'|'color'|'blackwhite', 'options': [...]} from the camera's day/night select in Home Assistant."""
        with self._ha(f"/api/states/select.{HA_DEVICE}_day_night_mode", timeout=6) as r:
            st = json.load(r)
        return {"mode": st.get("state"), "options": list(st.get("attributes", {}).get("options") or [])}

    def night_set(self, mode):
        if mode not in self.night_get()["options"]:
            raise ValueError("unknown night vision mode")
        self._ha("/api/services/select/select_option", {"entity_id": f"select.{HA_DEVICE}_day_night_mode", "option": mode}, timeout=8).close()

    def ptz_goto(self, name):
        self._ha("/api/services/select/select_option", {"entity_id": f"select.{HA_PTZ}_preset", "option": name}, timeout=8).close()


class StubBackends:
    """PR_STUB=1 (self-test): records every write, touches no device, plays nothing."""
    ptz_supported = False

    def __init__(self):
        self.calls = []
        self.level = 8

    def music(self, cmd):
        self.calls.append(("music", cmd))
        return {"pause": "Paused.", "resume": "Resuming.", "next": "Next song.",
                "previous": "Going back.", "now": "Playing Stub Song by Stub Band."}[cmd]

    def play(self, q, raw):
        self.calls.append(("play", q))
        return f"Playing {q}."

    def spotify_pending(self):
        return False

    def spotify_followup(self, text):
        return None

    def now(self):
        return {"text": "Playing Stub Song by Stub Band.", "title": "Stub Song", "artists": "Stub Band",
                "playing": True, "device": "Echo Show 5", "echo_device": "Echo Show 5", "level": self.level,
                "cap": core.volume_cap(),
                "art": "", "progress_ms": 83000, "duration_ms": 215000,
                "queue": ["Next Stub - Stub Band"]}

    STUB_DEVICES = [{"id": "stub-echo", "name": "Echo Show 5", "type": "Speaker", "active": True, "echo": True},
                    {"id": "stub-phone", "name": "Phone (stub)", "type": "Smartphone", "active": False, "echo": False}]

    def music_devices(self):
        return {"devices": [dict(d) for d in self.STUB_DEVICES]}

    def music_transfer(self, device=None, to_echo=False):
        t = next((d for d in self.STUB_DEVICES if (d["echo"] if to_echo else d["id"] == device)), None)
        if t is None:
            return None, "That device is not online. Open Spotify on the phone, then try again."
        self.calls.append(("transfer", t["id"]))
        return t["name"], f"Playing on {t['name']}."

    def volume(self, direction, level=None):
        cap = core.volume_cap()
        t, why = (core.set_target(level, self.level, cap) if direction == "set"
                  else core.step_target(direction, self.level, cap))
        self.calls.append(("volume", direction, t))
        if t is None:
            return f"That is the limit, volume {self.level}." if why == "cap" else f"Volume {self.level}."
        self.level = t
        return f"Volume {t}."

    def dog_status(self):
        return {"paused": False, "camera_ok": True, "state": {"dog_visible": True, "activity": "lying",
                                                               "region": "bed"}, "bed": {"on": True, "minutes": 12},
                "regions": {"bed": []}}

    def dog_switch(self, on):
        self.calls.append(("dog_switch", on))

    def camera_frame(self):
        self.calls.append(("camera_frame",))
        return STUB_JPEG

    def camera_start(self):
        self.calls.append(("camera_start",))
        return os.environ.get("PR_STUB_CAMERA", "ok") == "ok"

    def camera_stop(self):
        self.calls.append(("camera_stop",))
        return True

    def camera_ready(self):
        return True

    def camera_off(self):
        return False

    def camera_frames(self):
        while True:
            yield STUB_JPEG
            time.sleep(0.1)

    def transcribe(self, pcm):
        return os.environ.get("PR_STUB_TRANSCRIPT", "what's playing")

    def synthesize(self, text):
        return make_wav(b"\0\0" * 240, 24000)

    # intercom: a fake Echo (records calls, plays nothing)
    def echo_volume_get(self):
        return self.level

    def echo_volume_set(self, level):
        self.calls.append(("echo_volume", level))
        self.level = level
        return True

    def listener_state(self):
        return os.environ.get("PR_STUB_LISTENER", "idle")

    def music_pause_echo(self):
        return False

    def music_resume_echo(self):
        self.calls.append(("music", "resume"))

    def intercom_play(self, wav):
        self.calls.append(("intercom_play", len(wav)))

    def intercom_cleanup(self, wav):
        self.calls.append(("intercom_cleanup",))


# the stub camera's only picture: a 1x1 grey JPEG (no real frame is ever used in tests)
STUB_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0"
    "Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8A"
    "KpAH/9k=")


def save_frame(frame: bytes) -> str:
    """Save one held frame (only when the phone taps Save) to a private dir; returns the file name."""
    d = os.path.join(core.state_dir(), "snapshots")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    if len(os.listdir(d)) >= 200:
        raise OSError("snapshot folder is full (200 files)")
    name = time.strftime("snapshot-%Y%m%d-%H%M%S.jpg")
    fd = os.open(os.path.join(d, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(frame)
    return name


# ------------------------------------------------------------------ static page
def load_page():
    with open(os.path.join(HERE, "index.html"), "rb") as f:
        html = f.read()
    if os.environ.get("PR_TABS"):       # only these tabs (talk is always there); before the hashes, which cover the script
        want = [t for t in ("talk", "tv", "music", "dog", "people") if t == "talk" or t in os.environ["PR_TABS"].split(",")]
        html = re.sub(rb"const TABS = \[[^\]]*\];", b"const TABS = " + json.dumps(want).encode() + b";", html, count=1)
    if os.environ.get("ECHO_TV_ONE") == "on":
        name = json.dumps(os.environ.get("ECHO_TV_NAME") or "TV").replace("<", "\\u003c").encode()
        html = html.replace(b'const ONE_TV = "";', b"const ONE_TV = " + name + b";", 1)
    hashes = {}
    for tag in ("script", "style"):
        hashes[tag] = [base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode()
                       for m in re.finditer(rb"<" + tag.encode() + rb">(.*?)</" + tag.encode() + rb">", html, re.S)]
    csp = ("default-src 'none'; "
           "script-src " + " ".join(f"'sha256-{h}'" for h in hashes["script"]) + "; "
           "style-src " + " ".join(f"'sha256-{h}'" for h in hashes["style"]) + "; "
           "img-src 'self' blob: data: https://i.scdn.co; connect-src 'self'; media-src 'self' blob: data:; manifest-src 'self'; "
           "worker-src blob:; child-src blob:; "      # MapLibre's tile worker (People tab)
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return html, csp


ICON = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="20" '
        b'fill="#0e0f11"/><rect x="30" y="28" width="12" height="40" rx="3" fill="#1ed760"/>'
        b'<rect x="54" y="28" width="12" height="40" rx="3" fill="#1ed760"/></svg>')
MANIFEST = json.dumps({"name": "Home Dashboard", "short_name": "Home", "start_url": "/", "scope": "/",
                       "display": "standalone", "background_color": "#0e0f11", "theme_color": "#0e0f11",
                       "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml",
                                  "purpose": "any"}]}).encode()


# ------------------------------------------------------------------ HTTP
class App:
    def __init__(self, backends, token):
        self.b = backends
        self.ptz = core.PtzGuard(lambda act, *speed: backends.ptz(act, *speed), PTZ_HOLD_S, log=log, speed_used=lambda: getattr(backends, "ptz_speed_ok", True)) if getattr(backends, "ptz_supported", False) else None
        self.auth = core.Auth(token)
        self.rl = core.RateLimiter()
        self.html, self.csp = load_page()
        self.html_gz = gzip.compress(self.html)       # made once: the page is the same for everyone
        self.etag = '"' + hashlib.sha256(self.html).hexdigest() + '"'
        try:
            for d in (VOICE_CMDS_DIR, LISTENER_DIR):
                if d not in sys.path:
                    sys.path.insert(1, d)
            import voice_commands as vc
        except ImportError:
            vc = None
        self.vc = vc
        self.router = core.Router(backends, vc, None if STUB or os.environ.get("PR_HOME") == "off"
                                  else pr_home.load(LISTENER_DIR, log))
        self.router_lock = threading.Lock()
        # TV tab: real HA normally; in STUB mode only when a test points PR_TV_HA_URL at a fake HA
        tv_url = os.environ.get("PR_TV_HA_URL", "")
        self.tvr = None if os.environ.get("PR_TV") == "off" or (STUB and not tv_url) \
            else pr_tv.load(LISTENER_DIR, tv_url or None, log=log)
        self.cam = core.CameraGrants(float(os.environ.get("PR_CAMERA_GRANT_TTL", "90")))
        self.rtc, self.rtc_lock = {}, threading.Lock()      # camera grant -> its WebRTC session (at most one each)
        if os.environ.get("PR_CAMERA_ALWAYS_ON") == "1":      # rollback mode: the camera app is left alone
            self.power = core.CameraPower(lambda: True, lambda: True, backends.camera_ready, self.cam, log=log)
        else:
            self.power = core.CameraPower(backends.camera_start, backends.camera_stop, backends.camera_ready,
                                          self.cam, log=log)
        local = [f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"]
        self.origins = {o.lower() for o in [PUBLIC_ORIGIN] + local}
        pub = urllib.parse.urlsplit(PUBLIC_ORIGIN)
        self.hosts = {pub.netloc.lower(), pub.hostname.lower(), f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        self.wake = threading.Event()
        b = backends
        self.intercom = core.Intercom(b.intercom_play, b.intercom_cleanup, b.echo_volume_get, b.echo_volume_set,
                                      b.listener_state, b.music_pause_echo, b.music_resume_echo, core.write_mute,
                                      sleep=(lambda s: time.sleep(min(s, 0.05))) if STUB else time.sleep, log=log)
        threading.Thread(target=self.camera_watchdog, daemon=True, name="camera-watchdog").start()

    def camera_watchdog(self):
        """Sleeps until the next grant ends (or forever when there is none), then turns the
        camera off if no grant is left. Grant changes wake it through self.wake."""
        while True:
            nxt = self.cam.next_expiry()
            self.wake.wait(None if nxt is None else nxt + 0.2)
            self.wake.clear()
            try:
                self.power.settle("grant ended")
            except Exception as e:       # noqa: BLE001  keep the watchdog alive whatever happens
                log(f"camera watchdog: {type(e).__name__}")


class Handler(BaseHTTPRequestHandler):
    server_version = "phone-remote"
    sys_version = ""
    app: App = None

    def log_message(self, fmt, *args):      # path only, never a query string or body
        pass

    # helpers
    def client(self):
        peer = self.client_address[0]
        xff = self.headers.get("X-Forwarded-For", "")
        if xff and ipaddress.ip_address(peer).is_loopback:
            first = xff.split(",")[0].strip()
            try:
                return str(ipaddress.ip_address(first))
            except ValueError:
                return "bad-xff"
        return peer

    def user(self):
        return self.headers.get("Tailscale-User-Login", "")

    def send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        self.send_header("Cache-Control", extra.pop("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
        self.send_header("Content-Security-Policy", self.app.csp if ctype.startswith("text/html")
                         else "default-src 'none'; frame-ancestors 'none'")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def deny(self, code, why):
        self.send(code, {"error": why})

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None
        if n < 0 or n > limit:
            return None
        return self.rfile.read(n)

    def drain(self, ceiling=4 * 1024 * 1024):
        """Read and drop a refused body (up to a ceiling) so the 413 reaches a client that is still sending."""
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return
        while 0 < n <= ceiling:
            chunk = self.rfile.read(min(n, 65536))
            if not chunk:
                return
            n -= len(chunk)

    def json_body(self, limit=MAX_JSON):
        raw = self.body(limit)
        if raw is None:
            return None
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            return None
        return d if isinstance(d, dict) else None

    def authed(self):
        return self.app.auth.check_cookie(core.parse_cookie(self.headers.get("Cookie")))

    def gate(self):
        """Host + tailnet user + CSRF checks for every request; -> True when it may go on."""
        a = self.app
        if not core.host_ok(self.headers.get("Host"), a.hosts):
            self.deny(421, "wrong host")
            return False
        if ALLOWED_USERS and self.headers.get("X-Forwarded-For") and self.user().lower() not in ALLOWED_USERS:
            audit(self.client(), "forbidden user", False, user=self.user())
            self.deny(403, "not allowed")
            return False
        if not core.post_ok(self.command, self.headers.get("Origin"), self.headers.get(core.CSRF_HEADER),
                            self.headers.get("Sec-Fetch-Site"), a.origins):
            audit(self.client(), "csrf reject", False, self.path.split("?")[0][:40])
            self.deny(403, "bad origin")
            return False
        if not a.rl.allow(self.client(), "tv" if self.path.startswith("/api/tv/") else
                          "map" if self.path.startswith("/api/map/") else "api"):
            self.deny(429, "slow down")
            return False
        return True

    def need_auth(self):
        if self.authed():
            return True
        # an old cookie is no failed pairing: a page left open asks every few seconds, and would lock its own phone (then everyone) out.
        # A forged one gets nowhere either way: it is signed (HMAC-SHA256), and gate() limits the requests.
        self.deny(401, "pair first")
        return False

    # routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.gate():
            return
        a = self.app
        path, _, qs = self.path.partition("?")
        q = urllib.parse.parse_qs(qs)
        if path == "/":
            inm = [t.strip().removeprefix("W/") for t in (self.headers.get("If-None-Match") or "").split(",")]
            if a.etag in inm:          # the page is about 1 MB with MapLibre inline: unchanged -> 304, no body
                self.send_response(304)
                for k, v in (("ETag", a.etag), ("Cache-Control", "no-cache"), ("Vary", "Accept-Encoding"), ("X-Content-Type-Options", "nosniff")):
                    self.send_header(k, v)
                self.end_headers()
                return
            body, extra = a.html, {"ETag": a.etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
            if core.accepts_gzip(self.headers.get("Accept-Encoding")):
                body = a.html_gz
                extra.update({"Content-Encoding": "gzip", "ETag": "W/" + a.etag})      # weak: the same page, other bytes
            return self.send(200, body, "text/html; charset=utf-8", extra)
        if path == "/manifest.webmanifest":
            return self.send(200, MANIFEST, "application/manifest+json")
        if path == "/icon.svg":
            return self.send(200, ICON, "image/svg+xml")
        if path == "/healthz":
            return self.send(200, {"ok": True})
        if path == "/api/me":
            return self.send(200, {"authed": bool(self.authed()), "cap": core.volume_cap(), "ptz": self.app.ptz is not None,
                                              "warm": bool(getattr(self.app.b, "warm_supported", False) and SMOOTH_VIDEO)})
        if not self.need_auth():
            return
        try:
            if path == "/api/music/now":
                return self.send(200, a.b.now())
            if path == "/api/music/devices":
                try:
                    return self.send(200, a.b.music_devices())
                except Exception as e:          # noqa: BLE001  a SpotifyError says what is wrong
                    return self.send(502, {"devices": [], "reply": str(e)[:160] if
                                           e.__class__.__name__ == "SpotifyError" else "Spotify did not answer."})
            if path == "/api/tv/state":
                return self.tv_call(lambda t: t.state((q.get("tv") or [""])[0]))
            if path == "/api/dog/status":
                return self.send(200, core.dog_view(a.b.dog_status()))
            if path == "/api/dog/barks":
                names = os.listdir(BARK_CLIPS) if os.path.isdir(BARK_CLIPS) else []
                return self.send(200, {"clips": sorted(filter(BARK_CLIP_NAME.fullmatch, names), reverse=True)[:5]})
            if path.startswith("/api/dog/barks/"):
                name = path[len("/api/dog/barks/"):]
                if not BARK_CLIP_NAME.fullmatch(name):
                    return self.deny(404, "not found")
                with open(os.path.join(BARK_CLIPS, name), "rb") as f:
                    clip = f.read()
                audit(self.client(), "bark clip", detail=name, user=self.user())
                return self.send(200, clip, "audio/wav")
            if path == "/api/dog/ptz":
                if a.ptz is None:
                    return self.send(200, {"ok": False, "presets": []})
                try:
                    return self.send(200, {"ok": True, "presets": a.b.ptz_presets()})
                except (OSError, ValueError):
                    return self.send(200, {"ok": True, "presets": []})
            if path == "/api/dog/switches":
                if not getattr(a.b, "switches_supported", False):
                    return self.send(200, {"ok": False})
                try:
                    return self.send(200, dict(a.b.switches_get(), ok=True))
                except (OSError, ValueError):
                    return self.send(200, {"ok": False})
            if path == "/api/dog/clips":
                return self.send(200, {"clips": list_clips()})
            if path.startswith("/api/dog/clips/"):
                if not a.rl.allow(self.client(), "clips"):
                    return self.deny(429, "slow down")
                name = urllib.parse.unquote(path[len("/api/dog/clips/"):])
                if not CLIP_NAME.fullmatch(name):
                    return self.deny(404, "not found")
                audit(self.client(), "dog clip", detail=name, user=self.user())
                return self.send_clip(os.path.join(CLIPS_DIR, name))
            if path == "/api/people/places":
                try:
                    zones = pr_ha.zone_list(pr_home.ha_token(), **places_ws())
                    places = [home_place()] + [zone_place(z) for z in zones]
                except (OSError, ValueError, KeyError, AttributeError):
                    return self.send(502, {"error": "home assistant down"})
                return self.send(200, {"places": places})
            if path == "/api/people" or path == "/api/people/trail":
                if path == "/api/people":
                    url = PEOPLE + "/members"
                else:
                    member, day = (q.get("member") or [""])[0], (q.get("day") or [""])[0]
                    if not (PEOPLE_MEMBER.fullmatch(member) and PEOPLE_DAY.fullmatch(day)):
                        return self.deny(400, "bad member or day")
                    url = PEOPLE + "/trail?" + urllib.parse.urlencode({"member": member, "day": day})
                try:
                    data = http_json(url, None, 5)
                except urllib.error.HTTPError as e:     # the service answered: a 400 is the request (an old member link), not an outage
                    e.close()
                    if e.code == 400:
                        return self.deny(400, "unknown member or day")
                    return self.send(502, {"error": "people service down"})
                except (OSError, ValueError):
                    return self.send(502, {"error": "people service down"})
                return self.send(200, json.dumps(data).encode())
            if path.startswith("/api/map/"):
                rel = urllib.parse.unquote(path[len("/api/map/"):])
                if ".." in rel or "\\" in rel or "\0" in rel or not MAP_NAME.fullmatch(rel):
                    return self.deny(404, "not found")
                return self.send_file_range(os.path.join(MAP_DIR, rel), MAP_TYPES[os.path.splitext(rel)[1]],
                                            "private, max-age=86400")
            if path == "/api/dog/night":
                if not getattr(a.b, "night_supported", False):
                    return self.send(200, {"ok": False})
                try:
                    return self.send(200, dict(a.b.night_get(), ok=True))
                except (OSError, ValueError):
                    return self.send(200, {"ok": False})
            if path == "/api/dog/snapshot":
                return self.snapshot()
            if path == "/api/dog/camera/state":
                left = a.cam.left(self.headers.get(core.CAMERA_HEADER), self.client())
                if left is None:
                    return self.deny(403, "camera not confirmed")
                wait = min(max(float((q.get("wait") or ["0"])[0]), 0.0), 25.0)
                st, err = a.power.wait(wait)
                return self.send(200, {"state": st, "error": err, "left": round(a.cam.left(
                    self.headers.get(core.CAMERA_HEADER), self.client()) or 0, 1)})
            if path == "/api/dog/camera/power":
                return self.send(200, {"state": a.power.state, "granted": a.cam.live()})
            if path == "/api/dog/camera/live":
                return self.live_view((q.get("g") or [""])[0])
            if path == "/api/dog/camera/audio":
                return self.live_audio()
        except (ValueError, OSError) as e:
            return self.deny(502, type(e).__name__)
        self.deny(404, "not found")

    def do_POST(self):
        if not self.gate():
            return
        a, c, path = self.app, self.client(), self.path.split("?")[0]
        if path == "/api/pair":
            return self.pair()
        if path == "/api/logout":
            audit(c, "logout", user=self.user())
            return self.send(200, {"ok": True}, extra={"Set-Cookie": core.clear_cookie_header(COOKIE_SECURE)})
        if not self.need_auth():
            return
        try:
            if path == "/api/people/places":
                d = self.json_body()
                f = place_fields(d) if d is not None else None
                if f is None:
                    return self.deny(400, "bad place")
                try:
                    z = pr_ha.zone_create(pr_home.ha_token(), *f, **places_ws())
                    place = zone_place(z)
                except (OSError, ValueError, KeyError, AttributeError):
                    audit(c, "people place add", False, f[0], user=self.user())
                    return self.send(502, {"error": "home assistant refused"})
                audit(c, "people place add", detail=f[0], user=self.user())
                return self.send(200, place)
            if path == "/api/people/places/delete":
                d = self.json_body()
                zid = d.get("id") if d is not None else None
                if not isinstance(zid, str) or not zid or zid == "home":
                    return self.deny(400, "bad place")
                try:
                    tok = pr_home.ha_token()
                    if zid not in [z.get("id") for z in pr_ha.zone_list(tok, **places_ws())]:
                        return self.deny(404, "no such place")
                    pr_ha.zone_delete(tok, zid, **places_ws())
                except (OSError, ValueError, AttributeError):
                    audit(c, "people place delete", False, zid[:60], user=self.user())
                    return self.send(502, {"error": "home assistant refused"})
                audit(c, "people place delete", detail=zid[:60], user=self.user())
                return self.send(200, {"ok": True})
            if path == "/api/music":
                d = self.json_body() or {}
                act = d.get("action")
                if act in ("vol_up", "vol_down"):
                    if not a.rl.allow(c, "volume"):
                        return self.deny(429, "slow down")
                    reply = a.b.volume("up" if act == "vol_up" else "down")
                elif act in ("pause", "resume", "next", "previous"):
                    reply = a.b.music(act)
                else:
                    return self.deny(400, "bad action")
                audit(c, "music " + act, detail=reply[:60], user=self.user())
                return self.send(200, {"reply": reply})
            if path == "/api/music/transfer":
                d = self.json_body() or {}
                to_echo = d.get("to") == "echo"
                dev = d.get("device")
                if not to_echo and not (isinstance(dev, str) and 0 < len(dev) <= 80):
                    return self.deny(400, "bad device")
                if not a.rl.allow(c, "transfer"):
                    return self.deny(429, "slow down")
                name, reply = a.b.music_transfer(None if to_echo else dev, to_echo)
                audit(c, "music transfer", ok=name is not None, detail=(name or "not online")[:60], user=self.user())
                return self.send(200 if name else 409, {"reply": reply, "device": name})
            if path.startswith("/api/tv/"):
                return self.tv_post(path)
            if path.startswith("/api/dog/"):
                return self.dog_post(path)
            if path == "/api/voice":
                if not a.rl.allow(c, "voice"):
                    return self.deny(429, "slow down")
                if self.headers.get("Content-Type") != "application/octet-stream":
                    return self.deny(415, "pcm only")
                pcm = self.body(MAX_PCM)
                if pcm is None:
                    self.drain()          # a refused oversize body is read and dropped so the 400 reaches the phone
                if pcm is None or len(pcm) < MIN_PCM or len(pcm) % 2:
                    return self.deny(400, "bad audio")
                try:
                    text = a.b.transcribe(pcm)
                finally:
                    pcm = None                 # never kept: dropped as soon as it is transcribed
                speak = urllib.parse.parse_qs(self.path.partition("?")[2]).get("speak") == ["1"]
                return self.answer(text, "voice", speak)
            if path == "/api/text":
                if not a.rl.allow(c, "voice"):
                    return self.deny(429, "slow down")
                d = self.json_body() or {}
                text = str(d.get("text") or "")[:300]
                return self.answer(text, "text", bool(d.get("speak")))
        except Exception as e:                 # a back end failed: say so, keep the details in the journal
            log(f"{path}: {type(e).__name__}: {str(e)[:120]}")
            audit(c, path, False, type(e).__name__, user=self.user())
            return self.send(502, {"error": "back end failed", "reply": str(e)[:160]
                                   if e.__class__.__name__ == "SpotifyError" else "That did not work."})
        self.deny(404, "not found")

    # TV tab: whitelisted keys, power, YouTube TV and typing; no router lock (key presses run side by side);
    # nothing goes to the audit log (that log is the camera's), errors only go to the journal, never the token
    def tv_call(self, fn):
        t = self.app.tvr
        if t is None:
            return self.send(503, {"error": "tv off", "reply": "The TV remote is not set up."})
        try:
            out = fn(t)
        except pr_tv.TVError as e:
            return self.send(e.status, e.body or {"error": "tv", "reply": e.reply})
        except Exception as e:                 # noqa: BLE001  journal only, never the audit log
            log(f"tv: {type(e).__name__}")
            return self.send(502, {"error": "tv", "reply": "That did not work."})
        return self.send(200 if out.get("ok", True) else 502, out)

    def tv_post(self, path):
        d = self.json_body()
        if d is None:
            return self.deny(400, "bad body")
        tv = d.get("tv")
        if path == "/api/tv/key":
            return self.tv_call(lambda t: t.key(tv, d.get("key")))
        if path in ("/api/tv/power", "/api/tv/app", "/api/tv/text"):
            if not self.app.rl.allow(self.client(), "tvcmd"):
                return self.deny(429, "slow down")
            if path == "/api/tv/power":
                if not isinstance(d.get("on"), bool):
                    return self.deny(400, "bad power")
                return self.tv_call(lambda t: t.power(tv, d["on"]))
            if path == "/api/tv/app":
                return self.tv_call(lambda t: t.app(tv, d.get("app")))
            if not isinstance(d.get("text"), str):
                return self.deny(400, "bad text")
            return self.tv_call(lambda t: t.text(tv, d["text"]))
        return self.deny(404, "not found")

    def answer(self, text, how, speak):
        a, c = self.app, self.client()
        with a.router_lock:
            reply, label = a.router.handle(text)
        audit(c, f"{how} {label}", detail=f"{len(text)} chars in", user=self.user())
        out = {"heard": text, "reply": reply, "route": label}
        if speak and reply:
            try:
                out["audio"] = base64.b64encode(a.b.synthesize(reply)).decode()
            except Exception as e:
                log(f"tts: {type(e).__name__}")
        return self.send(200, out)

    # dog panel: status text, the watch switch, and the camera behind a confirm grant
    def snapshot(self):
        a, c = self.app, self.client()
        grant = self.headers.get(core.CAMERA_HEADER)
        if (self.headers.get(core.CSRF_HEADER) != "1"
                or self.headers.get("Sec-Fetch-Site") not in (None, "", "same-origin")):
            audit(c, "camera snapshot", False, "bad origin", user=self.user())
            return self.deny(403, "bad origin")
        if not a.rl.allow(c, "camera"):
            return self.deny(429, "slow down")
        if not a.cam.use(grant, c):
            audit(c, "camera snapshot", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        if a.power.state != "live":
            return self.deny(409, "camera not on")
        frame = a.b.camera_frame()
        a.cam.hold(grant, c, frame)
        audit(c, "camera snapshot", detail=f"{len(frame)} bytes", user=self.user())
        return self.send(200, frame, "image/jpeg")

    def live_audio(self):
        """The Echo mic as raw 16 kHz mono s16le, under the same rules as the live view: same-origin,
        cookie, this client's camera grant, camera on. Ends with the grant. Nothing is stored."""
        a, c = self.app, self.client()
        grant = self.headers.get(core.CAMERA_HEADER)
        if self.headers.get("Sec-Fetch-Site") != "same-origin":
            audit(c, "camera live sound", False, "not same-origin", user=self.user())
            return self.deny(403, "bad origin")
        if a.cam.left(grant, c) is None:
            audit(c, "camera live sound", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        if a.power.state != "live":
            return self.deny(409, "camera not on")
        if not a.rl.allow(c, "camera"):
            return self.deny(429, "slow down")
        with socket.socket(socket.AF_UNIX) as mic:
            mic.settimeout(1.0)
            mic.connect(LIVE_SOCK)          # OSError -> 502 from do_GET
            audit(c, "camera live sound", user=self.user())
            self.send_response(200)
            for k, v in (("Content-Type", "application/octet-stream"), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Cross-Origin-Resource-Policy", "same-origin")):
                self.send_header(k, v)
            self.end_headers()
            while a.cam.left(grant, c) is not None and a.power.state == "live":
                try:
                    data = mic.recv(4096)
                except socket.timeout:      # the listener sends nothing while the Echo itself is talking
                    continue
                except OSError:
                    break
                if not data:
                    break
                try:
                    self.wfile.write(data)
                except OSError:             # the phone stopped listening
                    break

    def live_view(self, grant):
        """MJPEG to the phone's <img> for the life of the grant, at most LIVE_FPS. An <img> cannot
        send our headers, so the grant rides in the query; the request must still be same-origin,
        carry the cookie, come from the grant's client, and the camera must be on."""
        a, c = self.app, self.client()
        if self.headers.get("Sec-Fetch-Site") != "same-origin":
            audit(c, "camera live view", False, "not same-origin", user=self.user())
            return self.deny(403, "bad origin")
        if a.cam.left(grant, c) is None:
            audit(c, "camera live view", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        if a.power.state != "live":
            return self.deny(409, "camera not on")
        if not a.cam.open_stream(grant, c):
            return self.deny(429, "live view already open")
        audit(c, "camera live view", user=self.user())
        sent, tries, gone = 0, 0, False
        frames = None
        t_view, nbytes, wsecs, nsrc = time.monotonic(), 0, 0.0, 0     # for the end-of-view log line: where the time goes
        try:
            self.send_response(200)
            for k, v in (("Content-Type", "multipart/x-mixed-replace; boundary=frame"), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                         ("Cross-Origin-Resource-Policy", "same-origin"),
                         ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")):
                self.send_header(k, v)
            self.end_headers()
            last = 0.0
            while not gone:
                got = 0
                frames = a.b.camera_frames()
                while True:
                    try:
                        jpg = next(frames)
                    except StopIteration:
                        break
                    except (OSError, ValueError) as e:       # proxy restart, Wi-Fi blip, stalled stream
                        log(f"camera live view: upstream {type(e).__name__}")
                        break
                    if a.cam.left(grant, c) is None or a.power.state != "live":
                        gone = True
                        break
                    now = time.monotonic()
                    nsrc += 1
                    if now - last < 0.8 / LIVE_FPS:      # 0.8: frames from a reader paced at the same rate jitter, and a hard 1/fps gap dropped every third one
                        continue
                    last = now
                    a.cam.hold(grant, c, jpg)            # the frame Save would keep; dropped with the grant
                    t_w = time.monotonic()
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                    wsecs += time.monotonic() - t_w
                    nbytes += len(jpg)
                    sent += 1
                    got += 1
                if gone or a.cam.left(grant, c) is None:
                    break
                # the stream dropped but the grant is valid: reconnect quietly (the phone sees no break)
                tries = 0 if got else tries + 1
                if tries > len(LIVE_RETRY):
                    log(f"camera live view: gave up after {len(LIVE_RETRY)} reconnects")
                    break
                try:
                    frames.close()
                except Exception:                        # noqa: BLE001
                    pass
                time.sleep(LIVE_RETRY[min(max(tries - 1, 0), len(LIVE_RETRY) - 1)])
                if a.cam.left(grant, c) is None:
                    break
                if a.b.camera_off():
                    log("camera live view: proxy reports camera off, grant live: starting it again")
                    a.power.restart()
                if a.power.state != "live":
                    break
        except (BrokenPipeError, ConnectionResetError):
            log("camera live view: phone left")
        except OSError:
            log("camera live view: connection closed")
        finally:
            try:
                if frames is not None:
                    frames.close()
            except Exception:                            # noqa: BLE001
                pass
            a.cam.close_stream(grant, c)
            dur = max(time.monotonic() - t_view, 0.001)
            log(f"camera live view ended after {sent} frames ({sent / dur:.1f}/s sent, {nsrc / dur:.1f}/s from the camera reader, "
                f"{nbytes / max(sent, 1) / 1024:.0f} KB a frame, {nbytes * 8 / dur / 1e6:.1f} Mbit/s, {wsecs / dur * 100:.0f}% of the time blocked writing to the phone)")

    def dog_post(self, path):
        a, c = self.app, self.client()
        if path == "/api/dog/watch":
            d = self.json_body() or {}
            if not isinstance(d.get("on"), bool):
                return self.deny(400, "on must be true or false")
            if not a.rl.allow(c, "dog"):
                return self.deny(429, "slow down")
            a.b.dog_switch(d["on"])
            audit(c, "dog watch " + ("on" if d["on"] else "off"), user=self.user())
            return self.send(200, {"reply": "Watching the dog again." if d["on"] else "Dog watching paused."})
        if path == "/api/dog/camera/grant":
            if not a.rl.allow(c, "camera"):
                return self.deny(429, "slow down")
            tok = a.cam.issue(c)
            audit(c, "camera grant", detail=f"{a.cam.ttl:.0f} s", user=self.user())
            a.wake.set()
            threading.Thread(target=a.power.turn_on, daemon=True, name="camera-on").start()
            return self.send(200, {"grant": tok, "ttl": a.cam.ttl, "uses": a.cam.MAX_USES,
                                   "max_total": a.cam.MAX_TOTAL})
        if path in ("/api/dog/camera/revoke", "/api/dog/camera/stop"):
            a.cam.revoke(self.headers.get(core.CAMERA_HEADER), c)
            a.wake.set()
            if a.ptz is not None:
                a.ptz.stop()          # a turn in progress ends with the grant
            off = a.power.settle("stopped on the phone")
            audit(c, "camera stop", ok=bool(off), detail="off" if off else "still on (another grant or stop failed)",
                  user=self.user())
            return self.send(200, {"ok": True, "off": bool(off), "state": a.power.state})
        if path == "/api/dog/camera/extend":
            left = a.cam.extend(self.headers.get(core.CAMERA_HEADER), c)
            if left is None:
                return self.deny(403, "camera not confirmed")
            a.wake.set()
            audit(c, "camera extend", detail=f"{left:.0f} s left", user=self.user())
            return self.send(200, {"left": round(left, 1)})
        if path == "/api/dog/intercom":
            return self.intercom()
        if path == "/api/dog/ptz":
            return self.ptz_move()
        if path == "/api/dog/webrtc":
            return self.webrtc_offer()
        if path == "/api/dog/webrtc/stop":
            return self.webrtc_stop()
        if path == "/api/dog/night":
            return self.night_post()
        if path == "/api/dog/switch":
            return self.switch_post()
        if path == "/api/dog/camera/warm":      # the open remote keeps the shared reader running; it shows nothing and needs no grant
            a.b.camera_warm()
            return self.send(200, {"ok": True})
        if path == "/api/dog/snapshot/save":
            frame = a.cam.frame(self.headers.get(core.CAMERA_HEADER), c)
            if frame is None and a.cam.left(self.headers.get(core.CAMERA_HEADER), c) is not None and a.power.state == "live":
                frame = a.b.camera_frame()       # a WebRTC view holds no JPEG frame here: take a fresh still
            if frame is None:
                return self.deny(403, "camera not confirmed")
            name = save_frame(frame)
            audit(c, "camera save", detail=name, user=self.user())
            return self.send(200, {"reply": "Saved on the computer.", "file": name})
        return self.deny(404, "not found")

    def webrtc_offer(self):
        """The live view over WebRTC (smooth steering): Home Assistant's go2rtc sends the camera's own H.264 to the
        phone, 20 fps and about 1 s behind, against 6-8 fps and 1.5-2 s for the MJPEG view. Same rules as the MJPEG view: the cookie
        and CSRF checks of every POST, a live grant from this client, the camera on. One session per grant; it ends with the grant."""
        a, c = self.app, self.client()
        grant = self.headers.get(core.CAMERA_HEADER)
        if not getattr(a.b, "webrtc_supported", False):
            return self.deny(404, "no webrtc")
        if not a.rl.allow(c, "camera"):
            return self.deny(429, "slow down")
        if a.cam.left(grant, c) is None:
            audit(c, "camera webrtc", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        if a.power.state != "live":
            return self.deny(409, "camera not on")
        d = self.json_body(limit=pr_ha.RTC_MAX_OFFER + 2048)
        sdp = d.get("sdp") if d else None
        if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > pr_ha.RTC_MAX_OFFER:
            return self.deny(400, "bad offer")
        self._rtc_drop(grant)
        t0 = time.monotonic()
        try:
            s = a.b.webrtc(sdp, lambda: a.cam.left(grant, c) is not None and a.power.state == "live")
        except (OSError, ValueError) as e:
            audit(c, "camera webrtc", False, f"{type(e).__name__}: {e}"[:80], user=self.user())
            return self.send(200, {"ok": False, "reply": "The smooth view did not start."})
        with a.rtc_lock:
            for k in [k for k, v in a.rtc.items() if v.closed.is_set()]:
                del a.rtc[k]
            a.rtc[grant] = s
        audit(c, "camera webrtc", detail=f"{len(s.candidates)} candidates in {(time.monotonic() - t0) * 1000:.0f} ms", user=self.user())
        return self.send(200, {"ok": True, "answer": s.answer, "candidates": s.candidates})

    def _rtc_drop(self, grant):
        with self.app.rtc_lock:
            s = self.app.rtc.pop(grant, None) if isinstance(grant, str) else None
        if s is not None:
            s.close()
        return s is not None

    def webrtc_stop(self):
        """The page gave up on WebRTC (or left it): end that session now. `why` is logged, so a failed connection can be diagnosed."""
        a, c = self.app, self.client()
        grant = self.headers.get(core.CAMERA_HEADER)
        if a.cam.left(grant, c) is None:
            return self.deny(403, "camera not confirmed")
        d = self.json_body() or {}
        why = re.sub(r"[^\w .:,()/-]", "", str(d.get("why", "")))[:60]
        ended = self._rtc_drop(grant)
        audit(c, "camera webrtc stop", detail=why or "-", user=self.user())
        return self.send(200, {"ok": True, "ended": ended})

    def switch_post(self):
        """Privacy mode (the lens cover) and Follow (auto-tracking): the cookie, the CSRF header and a live camera grant are required."""
        a, c = self.app, self.client()
        if not getattr(a.b, "switches_supported", False):
            return self.deny(404, "no switches")
        if a.cam.left(self.headers.get(core.CAMERA_HEADER), c) is None:
            audit(c, "camera switch", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        d = self.json_body()
        if d is None or not isinstance(d.get("name"), str) or not isinstance(d.get("on"), bool):
            return self.deny(400, "bad body")
        if not a.rl.allow(c, "dog"):
            return self.deny(429, "slow down")
        try:
            a.b.switch_set(d["name"][:20], d["on"])
        except ValueError:
            return self.deny(400, "unknown switch")
        except OSError as e:
            log(f"camera switch: {type(e).__name__}")
            return self.send(502, {"error": "camera did not answer", "reply": "The camera did not answer."})
        audit(c, "camera switch", detail=f"{d['name'][:20]} {'on' if d['on'] else 'off'}", user=self.user())
        return self.send(200, {"ok": True})

    def send_clip(self, path):
        """A saved clip, with Range support so the phone's video player can start playing and seek."""
        return Handler.send_file_range(self, path, "video/mp4")

    def send_file_range(self, path: str, ctype: str, cache: str = "no-store"):
        """A file with Range support (clips, the People map's .pmtiles, glyphs and sprites)."""
        try:
            size = os.path.getsize(path)
            f = open(path, "rb")
        except OSError:
            return self.deny(404, "not found")
        with f:
            start, end, code = 0, size - 1, 200
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(end - start + 1)), ("Accept-Ranges", "bytes"),
                         ("Cache-Control", cache), ("X-Content-Type-Options", "nosniff"), ("Cross-Origin-Resource-Policy", "same-origin"),
                         ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")):
                self.send_header(k, v)
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def night_post(self):
        """Night vision (the camera's day/night mode) from the live view: needs the cookie, the CSRF header and a live camera grant."""
        a, c = self.app, self.client()
        if not getattr(a.b, "night_supported", False):
            return self.deny(404, "no night vision switch")
        if a.cam.left(self.headers.get(core.CAMERA_HEADER), c) is None:
            audit(c, "night vision", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        d = self.json_body()
        if d is None or not isinstance(d.get("mode"), str):
            return self.deny(400, "bad body")
        if not a.rl.allow(c, "dog"):
            return self.deny(429, "slow down")
        try:
            a.b.night_set(d["mode"][:20])
        except ValueError:
            return self.deny(400, "unknown mode")
        except OSError as e:
            log(f"night vision: {type(e).__name__}")
            return self.send(502, {"error": "camera did not answer", "reply": "The camera did not answer."})
        audit(c, "night vision", detail=d["mode"][:20], user=self.user())
        return self.send(200, {"ok": True})

    def ptz_move(self):
        t0 = time.monotonic()
        try:
            return Handler._ptz_move(self)
        finally:
            if ptz_trace():
                log(f"ptz trace: request handled in {(time.monotonic() - t0) * 1000:.0f} ms")

    def _ptz_move(self):
        """Pan and tilt from the live view: the cookie, the CSRF header and a live camera grant from this client are all required."""
        a, c = self.app, self.client()
        if a.ptz is None:
            return self.deny(404, "no pan and tilt")
        if a.cam.left(self.headers.get(core.CAMERA_HEADER), c) is None:
            audit(c, "ptz", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        d = self.json_body()
        if d is None:
            return self.deny(400, "bad body")
        if not a.rl.allow(c, "ptz"):
            return self.deny(429, "slow down")
        try:
            if isinstance(d.get("preset"), str):
                name = d["preset"][:40]
                a.b.ptz_goto(name)
                audit(c, "ptz preset", detail=name, user=self.user())
                return self.send(200, {"ok": True})
            if "x" in d or "y" in d:              # joystick: {"x": -1..1, "y": -1..1}, screen coordinates (y>0 tilts down)
                try:
                    x, y = (float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else math.nan
                            for v in (d.get("x", 0), d.get("y", 0)))
                except OverflowError:             # an integer too big for a float
                    x = y = math.nan
                if not (math.isfinite(x) and math.isfinite(y)):
                    return self.deny(400, "bad vector")
                speed, dirs = a.ptz.vector(max(-1.0, min(1.0, x)), max(-1.0, min(1.0, y)))
                return self.send(200, {"ok": True, "speed": speed, "dirs": dirs})
            if d.get("dir") == "stop":
                a.ptz.stop()
            elif d.get("dir") in PTZ_DIRS:
                a.ptz.move(d["dir"])
            else:
                return self.deny(400, "bad direction")
        except (OSError, ValueError) as e:
            log(f"ptz: {type(e).__name__}")
            return self.send(502, {"error": "camera did not answer", "reply": "The camera did not answer."})
        return self.send(200, {"ok": True})

    def intercom(self):
        """Hold-to-speak from the live camera view: the cookie, the CSRF header and a live camera
        grant from this client are all required, so nobody can talk into the room unseen."""
        a, c = self.app, self.client()
        if a.cam.left(self.headers.get(core.CAMERA_HEADER), c) is None:
            audit(c, "intercom", False, "no grant", user=self.user())
            return self.deny(403, "camera not confirmed")
        if self.headers.get("Content-Type") != "application/octet-stream":
            return self.deny(415, "pcm only")
        if not a.rl.allow(c, "intercom"):
            return self.send(429, {"error": "slow down", "reply": "Too many in a row. Wait a few seconds."})
        pcm = self.body(core.INTERCOM_MAX_BYTES)
        if pcm is None:
            self.drain()
            return self.send(413, {"error": "too big", "reply": "That clip was too long. Keep it under 20 seconds."})
        code, out = a.intercom.send(pcm)
        pcm = None                                # never kept
        audit(c, "intercom", ok=code == 200, detail=out.get("error") or f"{out.get('seconds')} s",
              user=self.user())
        return self.send(code, out)

    def pair(self):
        a, c = self.app, self.client()
        if a.rl.locked(c) or not a.rl.allow(c, "pair"):
            audit(c, "pair locked", False, user=self.user())
            return self.deny(429, "locked; try later")
        d = self.json_body() or {}
        if not a.auth.check_token(d.get("token")):
            a.rl.fail(c)
            audit(c, "pair", False, user=self.user())
            return self.deny(401, "wrong token")
        a.rl.success(c)
        audit(c, "pair", True, user=self.user())
        return self.send(200, {"ok": True},
                         extra={"Set-Cookie": core.cookie_header(a.auth.make_cookie(), secure=COOKIE_SECURE)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, *a, **kw):
        self.sem = threading.BoundedSemaphore(MAX_THREADS)
        super().__init__(*a, **kw)

    def handle_error(self, request, client_address):
        """A phone that leaves mid-reply is not an error: one quiet line, no traceback."""
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            log("client left mid-reply")
            return
        super().handle_error(request, client_address)

    def process_request(self, request, client_address):
        if not self.sem.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\n\r\n")
            finally:
                self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(40)
            super().process_request_thread(request, client_address)
        finally:
            self.sem.release()


def serve():
    if not ipaddress.ip_address(HOST).is_loopback:
        raise SystemExit("refusing to listen on a non-loopback address; tailscale serve is the only way in")
    token = core.read_token()
    Handler.app = App(StubBackends() if STUB else (ReolinkBackends() if CAM_SOURCE == "reolink" else Backends()), token)
    token = None
    # the lens must never stay on across a restart or crash: stop the camera app once at start
    threading.Thread(target=Handler.app.power.sweep, daemon=True, name="camera-sweep").start()
    srv = Server((HOST, PORT), Handler)
    log(f"phone-remote on http://{HOST}:{PORT} (public origin {PUBLIC_ORIGIN}){' STUB MODE' if STUB else ''}")
    try:
        srv.serve_forever(poll_interval=3600)   # wakes on connections only: idle CPU ~0
    except KeyboardInterrupt:
        pass


def pair_link():
    tok = core.read_token()
    link = f"{PUBLIC_ORIGIN}/#pair={tok}"     # fragment: never sent to any server or log
    print("Scan this with the phone camera (it holds the remote's key: do not share or screenshot it).\n")
    try:
        subprocess.run(["qrencode", "-t", "ansiutf8", "-m", "2"], input=link.encode(), check=True)
    except (OSError, subprocess.CalledProcessError):
        print("(qrencode missing; type the link instead)")
    if "--show-link" in sys.argv:
        print(link)
    else:
        print("Add --show-link to print the link as text.")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "init":
        if os.path.exists(core.token_path()):
            raise SystemExit(f"{core.token_path()} exists; use rotate to replace it")
        core.write_token()
        print(f"Token created in {core.token_path()} (mode 600). Next: phone_remote.py pair")
    elif cmd == "rotate":
        core.write_token()
        print("New token written. Every paired phone is signed out once the service restarts:\n"
              "  systemctl --user restart phone-remote")
    elif cmd == "pair":
        pair_link()
    elif cmd == "serve":
        serve()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
