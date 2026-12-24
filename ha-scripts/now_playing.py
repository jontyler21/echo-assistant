"""What Spotify is playing on the Echo Show 5, for the home dashboard's bottom bar.

Runs inside the Claude bridge (claude_bridge.py), which serves it to the Echo through nginx
(/bridge/api/now_playing and /bridge/api/now_playing/art). The Echo never talks to Spotify or
the internet for this: the host polls, and the host fetches and shrinks the album art.

Sources, cheapest for the Echo first:
  1. Spotify Web API GET /me/player (official, PKCE token kept by spotify_host.py in
     ~/.config/spotify-host/token.json). Costs the Echo nothing. Only playback whose Connect
     device is the Echo ("Echo Show 5") counts; music on a phone is not shown.
  2. When the Web API is not set up or fails: one read-only `adb shell dumpsys media_session`
     (about 0.07 s on the Echo), parsed like spotify_echo.session(). No album art then.

Polling (host side): every POLL_PLAYING_S while playing, POLL_IDLE_S otherwise. A change of
track, state or art bumps `seq`, which wakes the dashboards' long poll.

The token is never logged, returned or copied; errors are reduced to a short class name.
"""
from __future__ import annotations

import fcntl
import hashlib
import io
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ECHO_DEVICE_NAME = os.environ.get("ECHO_SPOTIFY_DEVICE", "Echo Show 5")
SERIALS = (os.environ.get("ECHO_SERIAL_USB") or "no-usb-serial-set",
           os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555"))
LISTENER_DIR = os.environ.get("ECHO_LISTENER_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "echo-listener"))
POLL_PLAYING_S = float(os.environ.get("NOWPLAYING_POLL_PLAYING", "5"))
POLL_IDLE_S = float(os.environ.get("NOWPLAYING_POLL_IDLE", "20"))
ART_PX = int(os.environ.get("NOWPLAYING_ART_PX", "100"))
ART_MAX_BYTES = 3 * 1024 * 1024
SEEK_JUMP_MS = 8000          # a progress jump bigger than this (a seek) is pushed
PKG = "com.spotify.music"
# album art is fetched only from Spotify's own image CDNs, over HTTPS
ART_HOSTS = (".scdn.co", ".spotifycdn.com")

IDLE = {"source": "", "state": "idle", "title": "", "artist": "", "album": "",
        "art_url": "", "progress_ms": 0, "duration_ms": 0}


# ------------------------------------------------------------------ plumbing (mockable)
def _adb(script: str, timeout=6.0) -> str | None:
    """One read-only adb shell round trip, USB first, then Wi-Fi. None if unreachable."""
    for s in SERIALS:
        try:
            r = subprocess.run(["adb", "-s", s, "shell", script], capture_output=True,
                               text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            return r.stdout
    return None


def _spotify_host():
    """spotify_host (the listener's Web API code) if it is importable and signed in, else None."""
    if LISTENER_DIR not in sys.path:
        sys.path.append(LISTENER_DIR)
    try:
        import spotify_host as sh
    except ImportError:
        return None
    return sh if sh.configured() else None


def _api_get_player():
    """-> (status, json) of GET /me/player, or None when the Web API is not set up.
    The token refresh runs under a lock file so two of our threads never refresh at once
    (PKCE refresh tokens rotate)."""
    sh = _spotify_host()
    if sh is None:
        return None
    lock = os.path.join(sh.CONF_DIR, ".refresh.lock")
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        tok = sh.access_token()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    url = sh.API + "/me/player?" + urllib.parse.urlencode({"additional_types": "episode"})
    return sh._http("GET", url, headers={"Authorization": "Bearer " + tok})


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "echo-dashboard"})
    with urllib.request.urlopen(req, timeout=6) as r:
        data = r.read(ART_MAX_BYTES + 1)
    if len(data) > ART_MAX_BYTES:
        raise ValueError("art too large")
    return data


def _now() -> float:
    return time.time()


# ------------------------------------------------------------------ parsing
def from_api(status: int, js) -> dict | None:
    """Web API /me/player -> our view dict. None means "ask adb instead" (API error)."""
    if status == 204 or (status == 200 and not js):
        return dict(IDLE)
    if status != 200 or not isinstance(js, dict):
        return None
    dev = (js.get("device") or {}).get("name", "")
    item = js.get("item") or {}
    if dev != ECHO_DEVICE_NAME or not item:
        return dict(IDLE)
    if item.get("type") == "episode":
        artist = (item.get("show") or {}).get("name", "")
        album = ""
        images = item.get("images") or (item.get("show") or {}).get("images") or []
    else:
        artist = ", ".join(a.get("name", "") for a in item.get("artists") or [] if a.get("name"))
        album = (item.get("album") or {}).get("name", "")
        images = (item.get("album") or {}).get("images") or []
    return {"source": "spotify", "state": "playing" if js.get("is_playing") else "paused",
            "title": item.get("name", ""), "artist": artist, "album": album,
            "art_url": pick_image(images),
            "progress_ms": int(js.get("progress_ms") or 0),
            "duration_ms": int(item.get("duration_ms") or 0)}


def pick_image(images) -> str:
    """The smallest image at least ART_PX wide (Spotify lists 640, 300 and 64 px), else the
    biggest one there is."""
    imgs = [i for i in images or [] if isinstance(i, dict) and i.get("url")]
    if not imgs:
        return ""
    big = [i for i in imgs if (i.get("width") or 0) >= ART_PX]
    if big:
        return min(big, key=lambda i: i.get("width") or 0)["url"]
    return max(imgs, key=lambda i: i.get("width") or 0)["url"]


def from_dumpsys(out: str | None) -> dict | None:
    """`dumpsys media_session` -> our view dict; None when the Echo did not answer."""
    if out is None:
        return None
    m0 = re.search(r"\n {4}\S+ " + re.escape(PKG) + r"/\S+ \(userId=", out)
    if not m0:
        return dict(IDLE)
    blk = out[m0.end():m0.end() + 4000]
    nxt = re.search(r"\n {4}\S+ \S+/\S+ \(userId=", blk)
    if nxt:
        blk = blk[:nxt.start()]
    m = re.search(r"state=PlaybackState \{state=(\d+), position=(-?\d+)", blk)
    desc = re.search(r"description=(.*)", blk)
    state = int(m.group(1)) if m else None
    text = desc.group(1).strip() if desc else ""
    if state not in (2, 3) or not text or text == "null":
        return dict(IDLE)
    parts = [p.strip() for p in text.rsplit(", ", 2)]
    title, artist, album = (parts + ["", ""])[:3] if len(parts) >= 2 else (text, "", "")
    return {"source": "spotify", "state": "playing" if state == 3 else "paused",
            "title": title, "artist": artist, "album": album, "art_url": "",
            "progress_ms": max(int(m.group(2)), 0) if m else 0, "duration_ms": 0}


def art_allowed(url: str) -> bool:
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower()
    return p.scheme == "https" and any(host.endswith(h) for h in ART_HOSTS)


def shrink(data: bytes, px: int = ART_PX) -> bytes:
    """Any image -> a px x px JPEG (center crop), small enough for the Echo."""
    from PIL import Image
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        w, h = im.size
        s = min(w, h)
        im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
        im = im.resize((px, px), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82, optimize=True)
        return buf.getvalue()


# ------------------------------------------------------------------ the poller
class NowPlaying:
    """Holds the current view. poll_once() is blocking (run it in an executor); it returns True
    when the view changed enough to push to the dashboards."""

    def __init__(self):
        self.view = dict(IDLE)
        self.seq = 0
        self.at = _now()             # when progress_ms was measured
        self.paused_since = None
        self.via = ""                # "api" or "adb", for the health line
        self.errors = 0
        self.art_key = ""
        self.art_bytes = b""
        self._art_src = ""

    def interval(self) -> float:
        return POLL_PLAYING_S if self.view["state"] == "playing" else POLL_IDLE_S

    def read(self) -> dict | None:
        v = None
        try:
            r = _api_get_player()
            if r is not None:
                v = from_api(*r)
                if v is not None:
                    self.via = "api"
        except Exception as e:           # never let a token or URL into a log line
            self.errors += 1
            self.via = "api-error:" + type(e).__name__
        if v is None:
            v = from_dumpsys(_adb("dumpsys media_session"))
            if v is not None:
                self.via = "adb"
        return v

    def _update_art(self, url: str):
        if url == self._art_src:
            return
        self._art_src = url
        self.art_key, self.art_bytes = "", b""
        if not url or not art_allowed(url):
            return
        try:
            self.art_bytes = shrink(_fetch(url))
            self.art_key = hashlib.sha1(url.encode()).hexdigest()[:12]
        except Exception as e:
            self.errors += 1
            self.via += " art-error:" + type(e).__name__

    def poll_once(self) -> bool:
        v = self.read()
        if v is None:                    # nothing answered: keep the last view
            return False
        now = _now()
        old, old_at = self.view, self.at
        self._update_art(v["art_url"])
        changed = any(v[k] != old[k] for k in
                      ("source", "state", "title", "artist", "album", "art_url", "duration_ms"))
        if not changed and v["state"] == "playing":
            expect = old["progress_ms"] + (now - old_at) * 1000
            changed = abs(v["progress_ms"] - expect) > SEEK_JUMP_MS
        if v["state"] == "paused":
            if old["state"] != "paused" or self.paused_since is None:
                self.paused_since = now
        else:
            self.paused_since = None
        self.view, self.at = v, now
        if changed:
            self.seq += 1
        return changed

    def public(self) -> dict:
        """What the dashboard gets: no URLs to the internet, only the local art path."""
        now = _now()
        v = {k: self.view[k] for k in ("source", "state", "title", "artist", "album",
                                       "duration_ms")}
        prog = self.view["progress_ms"]
        if v["state"] == "playing":
            prog += int((now - self.at) * 1000)
        if v["duration_ms"]:
            prog = min(prog, v["duration_ms"])
        v["progress_ms"] = max(prog, 0)
        v["art"] = ("api/now_playing/art?v=" + self.art_key) if self.art_key else ""
        v["paused_for_s"] = int(now - self.paused_since) if self.paused_since else 0
        v["seq"] = self.seq
        v["now"] = now
        return v


if __name__ == "__main__":       # one-shot check: python3 -I now_playing.py
    np_ = NowPlaying()
    np_.poll_once()
    p = np_.public()
    print({k: p[k] for k in ("source", "state", "title", "artist", "art", "progress_ms",
                             "duration_ms", "paused_for_s")}, "via", np_.via,
          "art bytes", len(np_.art_bytes))
