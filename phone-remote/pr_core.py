"""phone-remote core: auth, rate limits, the volume cap and the phone's voice routing.

Pure logic only (no sockets). phone_remote.py wires it to HTTP and to the real back ends;
the unit tests drive it with fakes.

Secrets: the only secret this service owns is its token in ~/.config/phone-remote/token
(dir 700, file 600). It never touches the Home Assistant token. Nothing here logs a token,
a cookie, a transcript or audio.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import struct
import threading
import time

# ------------------------------------------------------------------ token file
TOKEN_BYTES = 32
COOKIE_NAME = "pr_s"
COOKIE_DAYS = 90


def conf_dir() -> str:
    return os.path.expanduser(os.environ.get("PR_CONF_DIR", "~/.config/phone-remote"))


def state_dir() -> str:
    return os.path.expanduser(os.environ.get("PR_STATE_DIR", "~/.local/state/phone-remote"))


def token_path() -> str:
    return os.path.join(conf_dir(), "token")


def _private_dir(path: str):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def write_token(path: str | None = None) -> None:
    """Create or replace the token (rotation). Written to a 600 temp file, then renamed."""
    path = path or token_path()
    _private_dir(os.path.dirname(path))
    tok = secrets.token_urlsafe(TOKEN_BYTES)
    tmp = path + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.replace(tmp, path)


def read_token(path: str | None = None) -> str:
    """-> the token; refuses a file or directory that others can read."""
    path = path or token_path()
    st = os.stat(path)
    if st.st_mode & 0o077 or os.stat(os.path.dirname(path)).st_mode & 0o077:
        raise PermissionError(f"{path} or its directory is readable by others; chmod 600 / 700")
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"{path} is not a regular file")
    with open(path) as f:
        tok = f.read().strip()
    if len(tok) < 32:
        raise ValueError("token too short; run: phone_remote.py rotate")
    return tok


# ------------------------------------------------------------------ cookies (stateless, signed)
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Auth:
    """The token is never put in a cookie. A cookie is `<payload>.<mac>`, signed with a key
    derived from the token, so rotating the token signs every phone out at once."""

    def __init__(self, token: str, days: int = COOKIE_DAYS):
        self._token = token.encode()
        self._key = hmac.new(self._token, b"phone-remote cookie v1", hashlib.sha256).digest()
        self.days = days

    def check_token(self, given) -> bool:
        if not isinstance(given, str) or not given or len(given) > 200:
            return False
        return hmac.compare_digest(given.encode(), self._token)

    def make_cookie(self, now: float | None = None) -> str:
        exp = int((now or time.time()) + self.days * 86400)
        payload = _b64(json.dumps({"sid": secrets.token_hex(8), "exp": exp}, separators=(",", ":")).encode())
        mac = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
        return payload + "." + mac

    def check_cookie(self, value, now: float | None = None):
        """-> session id, or None."""
        if not isinstance(value, str) or value.count(".") != 1 or len(value) > 400:
            return None
        payload, mac = value.split(".")
        want = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac.encode(), want.encode()):
            return None
        try:
            d = json.loads(_unb64(payload))
        except ValueError:
            return None
        if not isinstance(d, dict) or int(d.get("exp", 0)) < (now or time.time()):
            return None
        return str(d.get("sid", ""))[:16] or None


def cookie_header(value: str, days: int = COOKIE_DAYS, secure: bool = True) -> str:
    return (f"{COOKIE_NAME}={value}; Path=/; Max-Age={days * 86400}; HttpOnly; SameSite=Strict"
            + ("; Secure" if secure else ""))


def clear_cookie_header(secure: bool = True) -> str:
    return f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict" + ("; Secure" if secure else "")


def parse_cookie(header: str | None) -> str | None:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE_NAME:
            return v
    return None


# ------------------------------------------------------------------ request checks (CSRF / rebinding)
CSRF_HEADER = "X-Phone-Remote"


def host_ok(host: str | None, allowed_hosts) -> bool:
    return bool(host) and host.lower() in allowed_hosts


def accepts_gzip(accept_encoding: str | None) -> bool:
    for part in (accept_encoding or "").split(","):
        name, _, weight = part.partition(";")
        if name.strip().lower() == "gzip":
            return not re.fullmatch(r"q=0(\.0*)?", weight.strip())      # q=0 is how a client refuses it
    return False


def post_ok(method: str, origin: str | None, csrf: str | None, fetch_site: str | None, allowed_origins) -> bool:
    """A state-changing request needs: an allowed Origin, our custom header (cross-site pages
    cannot send it without a CORS preflight, which we never grant) and no cross-site fetch."""
    if method == "GET":
        return True
    if not origin or origin.lower() not in allowed_origins:
        return False
    if csrf != "1":
        return False
    return fetch_site in (None, "", "same-origin", "none")


# ------------------------------------------------------------------ rate limits and lockout
class RateLimiter:
    """Token buckets per (client, kind), plus pairing lockout: PAIR_FAILS failures from one
    client in PAIR_WINDOW lock that client out for LOCKOUT; GLOBAL_FAILS failures from anyone
    in an hour lock pairing for everyone for GLOBAL_LOCKOUT (behind tailscale serve every
    request comes from 127.0.0.1, so the per-client key is the tailnet IP it forwards)."""

    LIMITS = {"api": (60, 2.0), "voice": (6, 0.1), "volume": (4, 2.0), "pair": (5, 0.05),
              "dog": (4, 0.2), "clips": (30, 2.0), "camera": (8, 0.1), "transfer": (4, 0.2),
              "intercom": (4, 1 / 15),      # 4 clips in a row, then one every 15 s
              # TV tab: /api/tv/* uses "tv" instead of "api" (hold-to-repeat sends ~5 a second;
              # the phone sends at most one every 180 ms); power, apps and typing get the slower "tvcmd"
              "tv": (30, 8.0), "tvcmd": (6, 0.5),
              "ptz": (30, 6.0),      # pan/tilt: the phone repeats a hold about twice a second
              "map": (600, 60.0)}    # People map: /api/map/* tile range reads, glyphs and sprites come in bursts
    PAIR_FAILS, PAIR_WINDOW, LOCKOUT = 5, 900.0, 900.0
    GLOBAL_FAILS, GLOBAL_WINDOW, GLOBAL_LOCKOUT = 20, 3600.0, 3600.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.buckets = {}
        self.fails = {}
        self.locked_until = {}
        self.global_fails = []
        self.global_locked_until = 0.0

    def allow(self, client: str, kind: str = "api") -> bool:
        cap, rate = self.LIMITS[kind]
        now = self.clock()
        with self.lock:
            if len(self.buckets) > 2000:
                self.buckets.clear()
            tokens, t = self.buckets.get((client, kind), (cap, now))
            tokens = min(cap, tokens + (now - t) * rate)
            if tokens < 1:
                self.buckets[(client, kind)] = (tokens, now)
                return False
            self.buckets[(client, kind)] = (tokens - 1, now)
            return True

    def locked(self, client: str) -> bool:
        now = self.clock()
        with self.lock:
            return now < self.global_locked_until or now < self.locked_until.get(client, 0.0)

    def fail(self, client: str) -> None:
        now = self.clock()
        with self.lock:
            f = [t for t in self.fails.get(client, []) if now - t < self.PAIR_WINDOW] + [now]
            self.fails[client] = f
            if len(f) >= self.PAIR_FAILS:
                self.locked_until[client] = now + self.LOCKOUT
            self.global_fails = [t for t in self.global_fails if now - t < self.GLOBAL_WINDOW] + [now]
            if len(self.global_fails) >= self.GLOBAL_FAILS:
                self.global_locked_until = now + self.GLOBAL_LOCKOUT

    def success(self, client: str) -> None:
        with self.lock:
            self.fails.pop(client, None)


# ------------------------------------------------------------------ volume cap
SPOTIFY_STEPS = 15     # the Echo's media stream has 15 steps; HA's voice_echo_volume clamps 1..15


def volume_cap() -> int:
    try:
        return max(1, min(15, int(os.environ.get("PR_VOLUME_CAP", "15"))))
    except ValueError:
        return 15


def pct_to_level(pct) -> int:
    return max(0, min(SPOTIFY_STEPS, round(float(pct) * SPOTIFY_STEPS / 100)))


def level_to_pct(level: int) -> int:
    return max(0, min(100, round(int(level) * 100 / SPOTIFY_STEPS)))


def step_target(direction: str, current, cap: int):
    """One button press = one step. -> (target level or None, reason). Never above `cap`, never
    raises a level already at or above the cap, never sets anything when the level is unknown."""
    if current is None:
        return None, "unknown"
    current, cap = int(current), int(cap)
    if direction == "down":
        if current <= 1:
            return None, "floor"
        return current - 1, "ok"
    if direction == "up":
        if current >= cap:
            return None, "cap"
        return min(current + 1, cap), "ok"
    raise ValueError(direction)


# ------------------------------------------------------------------ approvals policy (g)
def approval_allowed(decision: str, question: str, is_destructive) -> bool:
    """Deny is always allowed. Approve from the phone only when the question names nothing
    destructive (voice_commands.is_destructive). Today the bridge has no approve endpoint, so
    the remote only reports what is waiting; this is the rule any future endpoint must use."""
    if decision == "deny":
        return True
    if decision == "approve":
        return not is_destructive(question or "")
    return False


# ------------------------------------------------------------------ voice routing (phone path)
# Mirrors echo_listener.handle(): Spotify follow-up first, then the voice_commands intents the
# listener serves, then the listener's own route()/music_route() rules (copied below because
# echo_listener.py is owned by another session and is not importable without side effects).
# Differences: no Echo screen navigation and no Home Assistant fallback (no HA token here).
PHONE_INTENTS = frozenset({"general.repeat", "dog.where", "dog.on_bed",
                           "dog.bed_time", "dog.activity", "dog.last_move", "dog.dark", "dog.person", "dog.pause",
                           "dog.resume", "volume.up", "volume.down", "volume.set"})

SPOTIFY = r"(?:spotify|spotifi|spotty fy|spot a fy)"
MUSIC = r"(?: the)?(?: music| song| track| spotify| playback)?"
NOT_HERE = ("That one works on the Echo itself (timers, reminders, cooking, agenda). "
            "TV, shopping list and scenes work here; other home devices: use Assist in the Home Assistant app.")


def music_route(words: str):
    if re.fullmatch(r"(?:pause|stop)(?: please)?", words):
        return "pause"
    if re.fullmatch(r"(?:pause|stop)" + MUSIC + r"(?: please)?", words):
        return "pause"
    if re.fullmatch(r"(?:resume|continue|unpause)" + MUSIC + r"(?: playing)?|keep playing"
                    r"|play (?:the )?music(?: again)?|play", words):
        return "resume"
    if re.fullmatch(r"(?:next|skip)(?: (?:the|this))?(?: song| track| one)?(?: please)?|skip it", words):
        return "next"
    if re.fullmatch(r"(?:previous|last) (?:song|track)|play the (?:previous|last) (?:song|track)", words):
        return "previous"
    if re.fullmatch(r"what(?: s| is) (?:playing|this song|that song|the song|this)(?: now)?"
                    r"|what song is (?:this|playing)|who(?: s| is) (?:this|singing|playing)", words):
        return "now"
    m = re.fullmatch(r"play (.+)", words)
    if m:
        return "play:" + m.group(1)
    return None


def route(text: str):
    """-> (kind, arg). kind: music | screen | other (listener's route, phone flavour)."""
    t = re.sub(r"^(?:hey |ok )?jarvis\b[,.!?]*\s*", "", text.lower().strip())
    words = " ".join(re.sub(r"[^a-z' ]", " ", t).split())
    if re.match(r"^(?:(?:open|show|launch|start|play)(?: me)?(?: the)? )?" + SPOTIFY + r"(?: app)?$", words):
        return ("screen", None) if " app" in words else ("music", "resume")
    if re.match(r"^(?:go home|go back|home dashboard|show home|open home)\b", words):
        return "screen", None
    mc = music_route(words.replace("'", " "))
    if mc:
        return "music", mc
    return "other", None


class Router:
    """Phone transcript -> (reply text, audit label). `b` is the back-end object (Backends in
    phone_remote.py, or a fake in tests) with: music(cmd)->str, play(query, raw)->str,
    spotify_pending()->bool, spotify_followup(text)->str|None, volume(direction|set, level)->str,
    dog_status()->dict|None,
    dog_switch(on)->None. `vc` is the voice_commands module."""

    def __init__(self, backends, vc, home=None):
        self.b = backends
        self.vc = vc
        self.home = home          # pr_home.Home or None: TV, shopping list, scenes (same matchers as the Echo)
        self.last_said = ""

    def handle(self, text: str):
        text = (text or "").strip()
        if not text:
            return "I did not hear anything.", "empty"
        reply, label = self._handle(text)
        self.last_said = reply
        return reply, label

    def _handle(self, text):
        b, vc = self.b, self.vc
        if b.spotify_pending():
            fu = b.spotify_followup(text)
            if fu:
                return fu, "spotify.followup"
        intent, args = vc.match(text) if vc else (None, {})
        if intent in PHONE_INTENTS:
            return self.intent(intent, args), "voice:" + intent
        if self.home is not None:
            h = self.home.handle(text)
            if h:
                return h
        kind, arg = route(text)
        if kind == "music":
            if arg.startswith("play:"):
                return b.play(arg.split(":", 1)[1], text), "music:play"
            return b.music(arg), "music:" + arg
        return NOT_HERE, kind

    def intent(self, intent, args):
        b, vc = self.b, self.vc
        if intent == "general.repeat":
            return self.last_said or "I have not said anything yet."
        if intent.startswith("volume."):
            if intent == "volume.set" and args.get("level") not in (None, "max"):
                return b.volume("set", int(args["level"]))
            return b.volume("down" if intent == "volume.down" else "up", None)
        if intent in ("dog.pause", "dog.resume"):
            on = intent == "dog.resume"
            b.dog_switch(on)
            return "Watching the dog again." if on else "Dog watching paused."
        return vc.dog_reply(intent, b.dog_status(), time.time())


def set_target(level: int, current, cap: int):
    """A spoken 'music volume N': lowering always works; raising goes through
    voice_commands.volume_target's rules (cap, at most +4) -- here reduced to the cap and +4."""
    if current is None:
        return None, "unknown"
    level, current, cap = max(1, int(level)), int(current), int(cap)
    if level <= current:
        return level, "ok"
    if current >= cap:
        return None, "cap"
    t = min(level, cap, current + 4)
    return t, ("ok" if t == level else "cap")


# ------------------------------------------------------------------ dog panel and camera grants
CAMERA_HEADER = "X-Camera-Grant"


def dog_view(st) -> dict:
    """dogwatch GET /status -> the few text fields the phone shows (no boxes, scores or frames)."""
    if not isinstance(st, dict):
        return {"ok": False}
    s = st.get("state") or {}
    bed = st.get("bed") or {}
    try:
        minutes = max(0, int(bed.get("minutes") or 0))
    except (TypeError, ValueError):
        minutes = 0
    return {"ok": True, "paused": bool(st.get("paused")), "camera_ok": bool(st.get("camera_ok")),
            "dark": bool(st.get("dark")), "visible": bool(s.get("dog_visible")),
            "activity": str(s.get("activity") or "")[:20], "region": str(s.get("region") or "")[:20],
            "last_seen": str(s.get("last_seen") or "")[:40], "now": str(st.get("now") or "")[:40],
            "bed_marked": "bed" in (st.get("regions") or {}), "bed_on": bool(bed.get("on")),
            "bed_minutes": minutes}


class CameraGrants:
    """The camera is off until the phone confirms. The confirm button POSTs for a grant (Origin and
    custom-header checked like every POST); the image endpoint then needs that grant in the
    X-Camera-Grant header. A grant is bound to the client that asked for it, lives `ttl` seconds
    (90 by default) and covers at most MAX_USES frames (the Refresh button). The last frame is held
    in memory inside the grant only, for Save, and is dropped with the grant."""

    MAX_USES = 6
    MAX_GRANTS = 4

    def __init__(self, ttl: float = 90.0, clock=time.monotonic):
        self.ttl = min(max(float(ttl), 1.0), 300.0)
        self.clock = clock
        self.lock = threading.Lock()
        self.grants = {}               # token -> {"exp", "client", "uses", "frame"}

    def _purge(self, now):
        for k in [k for k, g in self.grants.items() if g["exp"] <= now]:
            del self.grants[k]

    def _find(self, token, client, now):
        if not isinstance(token, str) or not 20 <= len(token) <= 64:
            return None, None
        self._purge(now)
        hit = None
        for k in list(self.grants):           # constant-time compare against every live grant
            if hmac.compare_digest(k.encode(), token.encode()):
                hit = k
        g = self.grants.get(hit) if hit else None
        if g is None or not hmac.compare_digest(g["client"].encode(), str(client).encode()):
            return None, None
        return hit, g

    def issue(self, client: str) -> str:
        now = self.clock()
        tok = secrets.token_urlsafe(24)
        with self.lock:
            self._purge(now)
            while len(self.grants) >= self.MAX_GRANTS:
                del self.grants[min(self.grants, key=lambda k: self.grants[k]["exp"])]
            self.grants[tok] = {"exp": now + self.ttl, "client": str(client), "uses": 0, "frame": None,
                                "t0": now, "streams": 0}
        return tok

    # A viewing session has no time limit while the page keeps asking: it extends its grant every 25 s while it is open and showing the
    # camera (so a phone that locks, closes the page or loses the connection stops within `ttl`). 12 h is only a backstop.
    MAX_TOTAL = float(os.environ.get("PR_CAMERA_MAX_TOTAL", "43200"))

    def extend(self, token, client):
        """One more `ttl` from now, never past MAX_TOTAL after issue. -> seconds left, or None."""
        now = self.clock()
        with self.lock:
            k, g = self._find(token, client, now)
            if g is None:
                return None
            g["exp"] = min(now + self.ttl, g["t0"] + self.MAX_TOTAL)
            return g["exp"] - now

    def left(self, token, client):
        now = self.clock()
        with self.lock:
            k, g = self._find(token, client, now)
            return None if g is None else g["exp"] - now

    def live(self) -> bool:
        """Is any grant still running? The camera may only be on while this is true."""
        with self.lock:
            self._purge(self.clock())
            return bool(self.grants)

    def next_expiry(self):
        """Seconds until the next grant ends, or None when there is none."""
        now = self.clock()
        with self.lock:
            self._purge(now)
            return min((g["exp"] - now for g in self.grants.values()), default=None)

    def open_stream(self, token, client) -> bool:
        """At most one live view per grant at a time."""
        with self.lock:
            k, g = self._find(token, client, self.clock())
            if g is None or g["streams"] >= 1:
                return False
            g["streams"] += 1
            return True

    def close_stream(self, token, client):
        with self.lock:
            k, g = self._find(token, client, self.clock())
            if g is not None:
                g["streams"] = max(0, g["streams"] - 1)

    def use(self, token, client) -> bool:
        """One frame fetch: True while the grant is live, owned by `client` and has uses left."""
        with self.lock:
            k, g = self._find(token, client, self.clock())
            if g is None or g["uses"] >= self.MAX_USES:
                return False
            g["uses"] += 1
            return True

    def hold(self, token, client, frame: bytes) -> None:
        with self.lock:
            k, g = self._find(token, client, self.clock())
            if g is not None:
                g["frame"] = frame

    def frame(self, token, client):
        with self.lock:
            k, g = self._find(token, client, self.clock())
            return g["frame"] if g is not None else None

    def revoke(self, token, client) -> None:
        with self.lock:
            k, g = self._find(token, client, self.clock())
            if k:
                del self.grants[k]


class CameraPower:
    """The Echo's camera app runs only while a phone grant is live (request-only camera).

    start() -> bool  starts the app (firewall first); stop() -> bool force-stops it and says
    whether the process is gone; ready() -> bool is true once the host proxy serves a frame.
    Every path that ends a grant calls settle(), which turns the camera off when no grant is
    left; phone_remote also runs settle() from a timer at each grant's expiry and stops the
    app once at service start, so a restart or crash never leaves the lens on."""

    READY_S = 30.0
    POLL_S = 0.25     # between "is there a picture yet?" checks while starting (local proxy, cheap); was 1.0

    def __init__(self, start, stop, ready, grants, clock=time.monotonic, sleep=time.sleep, log=lambda m: None):
        self._start, self._stop, self._ready = start, stop, ready
        self.grants, self.clock, self.sleep, self.log = grants, clock, sleep, log
        self.cond = threading.Condition()
        self.state = "off"
        self.error = ""
        self.lock = threading.Lock()      # one start or stop at a time

    def _set(self, state, error=""):
        with self.cond:
            self.state, self.error = state, error
            self.cond.notify_all()

    def turn_on(self):
        """Called in a worker thread after a grant is issued. Fails closed: any error stops it."""
        with self.lock:
            if self.state in ("starting", "live") or not self.grants.live():
                return
            self._set("starting")
            try:
                ok = self._start()
            except Exception as e:          # noqa: BLE001  (an adb or firewall failure)
                ok, why = False, type(e).__name__
            else:
                why = "" if ok else "start refused"
            if ok:
                end = self.clock() + self.READY_S
                while self.clock() < end and self.grants.live():
                    try:
                        if self._ready():
                            break
                    except Exception:       # noqa: BLE001
                        pass
                    self.sleep(self.POLL_S)
                else:
                    ok, why = False, "no picture" if self.grants.live() else "grant ended"
            if ok and self.grants.live():
                self._set("live")
                self.log("camera live")
                return
            self.log(f"camera did not start: {why}")
            self._off_locked(why or "grant ended", "failed")

    def restart(self):
        """The proxy reports the camera off while a grant is live (the Echo killed the app): run the
        normal start path again. No-op without a live grant or while a start is already running."""
        if not self.grants.live():
            return False
        with self.cond:
            if self.state == "live":
                self._set("off", "camera went off")
        self.log("camera restart (proxy reports camera off, grant live)")
        self.turn_on()
        return self.state == "live"

    def _off_locked(self, why, state="off"):
        try:
            gone = self._stop()
        except Exception as e:              # noqa: BLE001
            gone, why = False, f"{why}; stop failed: {type(e).__name__}"
        self._set(state, why if gone else (why + "; app may still run").strip("; "))
        self.log(f"camera off ({why})" + ("" if gone else ", stop not confirmed"))
        return gone

    def settle(self, why="grant ended"):
        """Turn the camera off when no grant is live. Safe to call any time, from any thread."""
        if self.grants.live():
            return False
        with self.lock:
            if self.grants.live():
                return False
            if self.state == "off":
                return True
            return self._off_locked(why)

    def sweep(self):
        """At service start: stop the app whatever state it was left in."""
        with self.lock:
            return self._off_locked("service start")

    def wait(self, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.state != "starting", timeout=timeout)
            return self.state, self.error




# ------------------------------------------------------------------ intercom
# the owner speaks to the dog from the camera view: the phone sends 16 kHz mono S16 PCM, the host
# levels it, adds a soft two-note chime and plays it on the Echo's speaker at a capped level,
# then puts the volume back. The listener's mic ignores the Echo while the mute file says so.
INTERCOM_RATE = 16000
INTERCOM_MAX_S = 20.0
INTERCOM_MIN_S = 0.4
INTERCOM_MAX_BYTES = int(INTERCOM_RATE * 2 * (INTERCOM_MAX_S + 0.5))   # a little slack for the phone's timer
INTERCOM_MIN_BYTES = int(INTERCOM_RATE * 2 * INTERCOM_MIN_S)
LISTENER_BUSY = ("wake", "listening", "thinking", "speaking")
PLAY_DELAY = 0.6       # MQTT publish -> sound on the Echo (the listener measured 0.1-0.4 s)
MUTE_TAIL = 1.0        # the mic stays deaf this long after the clip should have ended


def intercom_level(cap: int | None = None) -> int:
    """Echo media level for intercom clips: PR_INTERCOM_LEVEL (default 7), never above the cap."""
    cap = volume_cap() if cap is None else cap
    try:
        lvl = int(os.environ.get("PR_INTERCOM_LEVEL", "7"))
    except ValueError:
        lvl = 7
    return max(1, min(cap, lvl))


def intercom_chime_on() -> bool:
    return os.environ.get("PR_INTERCOM_CHIME", "1").strip().lower() not in ("0", "off", "false", "no")


def mute_file() -> str:
    return os.environ.get("PR_INTERCOM_MUTE_FILE") or os.path.join(state_dir(), "intercom-mute")


def write_mute(until_epoch: float, path: str | None = None) -> None:
    """Tell the listener its mic must ignore everything until this wall-clock time (0 = now)."""
    path = path or mute_file()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"{until_epoch:.3f}\n")
    os.replace(tmp, path)


def wav_bytes(pcm: bytes, rate: int = INTERCOM_RATE) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) +
            b"data" + struct.pack("<I", len(pcm)) + pcm)


def chime_pcm(rate: int = INTERCOM_RATE, amp: float = 0.22) -> bytes:
    """A soft rising two-note chime (C6 then E6, 110 ms each) and 150 ms of quiet after it."""
    import array
    out = array.array("h")
    for f in (1046.5, 1318.5):
        n = int(0.11 * rate)
        for i in range(n):
            t = i / rate
            env = min(1.0, i / (0.005 * rate)) * math.exp(-t * 22)
            out.append(int(32767 * amp * env * math.sin(2 * math.pi * f * t)))
    out.extend([0] * int(0.15 * rate))
    return out.tobytes()


class SilentClip(ValueError):
    pass


def shape_pcm(pcm: bytes, rate: int = INTERCOM_RATE, peak: float = 0.7, max_gain: float = 6.0) -> bytes:
    """Level a phone clip: remove DC, scale the peak to `peak` of full scale (gain at most
    max_gain, never louder than that), 15 ms fades. Raises SilentClip when nothing was said."""
    import array
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not a:
        raise SilentClip("empty")
    n = len(a)
    mean = sum(a) / n
    m = max(abs(v - mean) for v in a)
    rms = math.sqrt(sum((v - mean) ** 2 for v in a[::4]) / max(1, len(a[::4])))
    if m < 300 or rms < 40:          # below about -40 dBFS: a held button and no voice
        raise SilentClip("silent")
    g = min(max_gain, peak * 32767 / m)
    fade = max(1, int(0.015 * rate))
    out = array.array("h", bytes(2 * n))
    for i, v in enumerate(a):
        e = g
        if i < fade:
            e *= i / fade
        elif i >= n - fade:
            e *= (n - 1 - i) / fade
        x = int((v - mean) * e)
        out[i] = 32767 if x > 32767 else (-32768 if x < -32768 else x)
    return out.tobytes()


class Intercom:
    """One clip at a time to the Echo's speaker. Every device action comes in as a callable, so the
    tests run it against a fake Echo:
      play(wav)             write the WAV where HA serves it and tell WallPanel to play it
      cleanup(wav)          scrub the served copy afterwards (no audio is kept)
      volume_get()          Echo media level 0..15, or None when it cannot be read
      volume_set(n)         set it (True on success)
      listener_state()      the listener's voice state ("idle", "speaking", ...; "unknown" if down)
      music_pause()         pause music playing on the Echo; True if it paused something
      music_resume()        resume it
      mute(until_epoch)     tell the listener's mic to ignore the Echo until then (0 = now)
    """

    def __init__(self, play, cleanup, volume_get, volume_set, listener_state, music_pause, music_resume,
                 mute, cap=None, sleep=time.sleep, wall=time.time, log=lambda m: None):
        self.play, self.cleanup = play, cleanup
        self.volume_get, self.volume_set = volume_get, volume_set
        self.listener_state = listener_state
        self.music_pause, self.music_resume = music_pause, music_resume
        self.mute = mute
        self.cap = cap
        self.sleep, self.wall, self.log = sleep, wall, log
        self.lock = threading.Lock()

    def build(self, pcm: bytes) -> bytes:
        body = shape_pcm(pcm)
        return wav_bytes((chime_pcm() if intercom_chime_on() else b"") + body)

    def send(self, pcm: bytes):
        """-> (http status, reply dict). Blocks until the clip has played (at most ~25 s)."""
        if pcm is None or len(pcm) % 2 or len(pcm) > INTERCOM_MAX_BYTES:
            return 400, {"error": "bad audio", "reply": "That clip was too long. Keep it under 20 seconds."}
        if len(pcm) < INTERCOM_MIN_BYTES:
            return 400, {"error": "too short", "reply": "Too short. Hold the button while you speak."}
        if not self.lock.acquire(blocking=False):
            return 409, {"error": "busy", "reply": "Still playing the last one. Try again in a moment."}
        try:
            try:
                st = self.listener_state() or "unknown"
            except Exception:                    # noqa: BLE001  bridge down: the clip still goes
                st = "unknown"
            if st in LISTENER_BUSY:
                return 409, {"error": "echo busy",
                             "reply": "The Echo is in a conversation right now. Try again in a few seconds."}
            try:
                wav = self.build(pcm)
            except SilentClip:
                return 422, {"error": "silent", "reply": "I heard nothing. Hold the button and speak."}
            finally:
                pcm = None
            secs = (len(wav) - 44) / (2 * INTERCOM_RATE)
            return self._play(wav, secs)
        finally:
            self.lock.release()

    def _play(self, wav, secs):
        cap = volume_cap() if self.cap is None else self.cap
        target = intercom_level(cap)
        paused = prev = None
        changed = False
        played = False
        try:
            try:
                paused = bool(self.music_pause())
            except Exception as e:               # noqa: BLE001
                self.log(f"intercom: music pause failed ({type(e).__name__})")
            try:
                prev = self.volume_get()
            except Exception:                    # noqa: BLE001
                prev = None
            if prev is not None and prev != target:
                changed = bool(self.volume_set(target))
            elif prev is None:
                self.log("intercom: could not read the Echo volume; playing at its current level")
            self.mute(self.wall() + PLAY_DELAY + secs + MUTE_TAIL)
            self.play(wav)
            played = True
            self.sleep(PLAY_DELAY + secs + 0.3)
        except Exception as e:                   # noqa: BLE001
            self.log(f"intercom: play failed: {type(e).__name__}: {str(e)[:100]}")
            if not played:
                try:
                    self.mute(0)
                except Exception:                # noqa: BLE001
                    pass
            return 502, {"error": "play failed", "reply": "The Echo did not play it."}
        finally:
            if changed:
                try:
                    self.volume_set(prev)
                except Exception as e:           # noqa: BLE001
                    self.log(f"intercom: volume restore failed ({type(e).__name__})")
            if played:
                try:
                    self.cleanup(wav)
                except Exception:                # noqa: BLE001
                    pass
            if paused:
                try:
                    self.music_resume()
                except Exception:                # noqa: BLE001
                    pass
        self.log(f"intercom: played {secs:.1f} s at level {target if (changed or prev == target) else prev}"
                 f" (was {prev}){'; music paused and resumed' if paused else ''}")
        return 200, {"reply": "Played on the Echo.", "seconds": round(secs, 1),
                     "level": target if (changed or prev == target) else prev}


PTZ_DEAD = 0.2                 # joystick: below this deflection the camera stops
PTZ_SPEED_SLOW, PTZ_SPEED_FAST = 4, 40   # Reolink ptz_move speed (Home Assistant allows 1..64) just past the dead zone .. full deflection
PTZ_DIAG = 0.414               # tan 22.5 deg: a minor axis smaller than this share of the major one is ignored (pure pan or tilt)
PTZ_PULSE_S = 0.2              # a diagonal alternates pan and tilt commands this often (Home Assistant has no diagonal move)


def ptz_plan(x, y):
    """Joystick vector (screen coordinates: x>0 right, y>0 down, each -1..1) -> None (stop) or (speed, [(direction, share), ...]).
    One entry for a straight move; two for a diagonal, the shares (summing to 1) being the time each axis gets."""
    x, y = max(-1.0, min(1.0, float(x))), max(-1.0, min(1.0, float(y)))
    mag = min(1.0, math.hypot(x, y))
    if mag < PTZ_DEAD:
        return None
    speed = int(round(PTZ_SPEED_SLOW + (PTZ_SPEED_FAST - PTZ_SPEED_SLOW) * (mag - PTZ_DEAD) / (1.0 - PTZ_DEAD)))
    pan, tilt = ("right" if x > 0 else "left"), ("down" if y > 0 else "up")
    ax, ay = abs(x), abs(y)
    if ay < PTZ_DIAG * ax:
        return speed, [(pan, 1.0)]
    if ax < PTZ_DIAG * ay:
        return speed, [(tilt, 1.0)]
    return speed, [(pan, ax / (ax + ay)), (tilt, ay / (ax + ay))]


class PtzGuard:
    """Pan/tilt that cannot run away. Home Assistant's buttons start a move that lasts until "stop", so a lost release or a
    phone that drops off would leave the camera turning into its stop. A move therefore lasts only `hold_s`; the phone repeats it
    while a finger is down (repeats just extend the time), and a watchdog sends the stop when the repeats end.
    vector(x, y) is the joystick form: a speed from the deflection, and a diagonal made of alternating pan and tilt pulses."""

    def __init__(self, press, hold_s=0.9, clock=time.monotonic, log=lambda m: None, start_thread=True, pulse_s=PTZ_PULSE_S, speed_used=lambda: True):
        self.press, self.hold_s, self.clock, self.log, self.start_thread = press, hold_s, clock, log, start_thread
        self.speed_used = speed_used      # False when the camera takes no move speed: a change of deflection alone must not send another press
        self.pulse_s = pulse_s
        self.lock = threading.Lock()
        self.dir, self.deadline, self.thread = None, 0.0, None
        self.speed, self.plan, self.credit, self.next_pulse, self.last = None, None, {}, 0.0, None
        self.latest = None                # the newest joystick push that arrived while a press was in flight

    def _press(self, action, speed=None):
        try:
            if speed is None:
                self.press(action)
            else:
                self.press(action, speed)
        except Exception as e:          # noqa: BLE001  the camera or Home Assistant did not answer: say so, never raise
            self.log(f"ptz {action}: {type(e).__name__}")

    def _arm(self):
        self.deadline = self.clock() + self.hold_s
        if self.start_thread and (self.thread is None or not self.thread.is_alive()):
            self.thread = threading.Thread(target=self._watch, daemon=True, name="ptz-guard")
            self.thread.start()

    def move(self, direction):
        with self.lock:
            self.plan = None
            if self.dir != direction or self.speed is not None:
                if self.dir is not None:
                    self._press("stop")
                self._press(direction)
                self.dir, self.speed = direction, None
            self._arm()

    def vector(self, x, y):
        """Joystick: -> (speed, [directions]); (0, []) means it stopped (dead zone). While another request is in the middle of a camera
        press (about 100-270 ms through Home Assistant) a newer push does not queue behind it: the newest one is kept and the thread
        that holds the lock applies it as soon as its press is done, so stale pushes are dropped instead of played back late."""
        plan = ptz_plan(x, y)
        if plan is None:
            self.stop()
            return 0, []
        speed, axes = plan
        if not self.lock.acquire(blocking=False):
            self.latest = (x, y)
            return speed, [d for d, _ in axes]
        try:
            self._vector_locked(speed, axes)
            while self.latest is not None:
                x2, y2 = self.latest
                self.latest = None
                plan2 = ptz_plan(x2, y2)
                if plan2 is None:
                    self._press("stop")
                    self.dir, self.speed, self.plan = None, None, None
                else:
                    self._vector_locked(*plan2)
        finally:
            self.lock.release()
        return speed, [d for d, _ in axes]

    def _vector_locked(self, speed, axes):
        if len(axes) == 1:
            self.plan = None
            if self.dir != axes[0][0] or (self.speed != speed and self.speed_used()):
                self._press(axes[0][0], speed)          # a new direction replaces the old one: no stop in between
                self.dir, self.speed = axes[0][0], speed
        else:
            if self.plan is None or [d for d, _ in self.plan] != [d for d, _ in axes]:
                self.credit, self.next_pulse = {d: 0.0 for d, _ in axes}, 0.0
                self.last = (self.dir, self.speed)
            self.plan, self.speed = axes, speed
            self._pulse()
        self._arm()

    def _pulse(self):
        """Diagonal: when a pulse is due, give it to the axis owed the most time (shares add up per pulse)."""
        now = self.clock()
        if now < self.next_pulse:
            return
        for d, share in self.plan:
            self.credit[d] = self.credit.get(d, 0.0) + share
        d = max(self.plan, key=lambda p: self.credit[p[0]])[0]
        self.credit[d] -= 1.0
        if d != (self.last or (None,))[0] or ((d, self.speed) != self.last and self.speed_used()):
            self._press(d, self.speed)
            self.last = (d, self.speed)
        self.dir, self.next_pulse = d, now + self.pulse_s

    def stop(self):
        self.latest = None                # a queued push must not start a move after this stop
        with self.lock:
            self._press("stop")
            self.dir, self.speed, self.plan = None, None, None

    def check(self):
        """One watchdog step: True while a move is still running."""
        with self.lock:
            if self.dir is None:
                return False
            if self.clock() >= self.deadline:
                self._press("stop")
                self.dir, self.speed, self.plan = None, None, None
                return False
            if self.plan is not None:
                self._pulse()
            return True

    def _watch(self):
        while self.check():
            time.sleep(0.05)
