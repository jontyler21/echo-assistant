"""phone-remote: the TV tab. A full remote for two TVs through Home Assistant.

Only the Android TV Remote entities are used (never the old Cast ones):
    tcl = remote.living_room_tv + media_player.living_room_tv_2       onn = remote.tv_box + media_player.tv_box
Nothing here is a general service call: the TV name, the key and the app come from fixed whitelists below.
Key presses take no lock (they are fast, independent HA calls with a short timeout); only the onn's YouTube TV
key sequence (from echo-listener/echo_tv.py, imported read-only, never edited) holds a lock, so two of them never
interleave. The HA token comes from pr_home.ha_token() (the listener's private env file) and is never logged."""
import json
import os
import re
import threading
import urllib.error
import urllib.request

import pr_home

TVS = {
    "tcl": {"remote": os.environ.get("ECHO_TV_REMOTE", "remote.living_room_tv"), "player": os.environ.get("ECHO_TV_PLAYER", "media_player.living_room_tv_2"),
            "name": os.environ.get("ECHO_TV_NAME", "First TV")},
    "onn": {"remote": os.environ.get("ECHO_TV_BOX_REMOTE", "remote.tv_box"), "player": os.environ.get("ECHO_TV_BOX_PLAYER", "media_player.tv_box"),
            "name": os.environ.get("ECHO_TV_BOX_NAME", "Second TV")},
}
# every key the phone may send; anything else is refused before HA is called
KEYS = frozenset({
    "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_CENTER", "BACK", "HOME", "MENU",
    "VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE", "MEDIA_PLAY_PAUSE", "MEDIA_NEXT", "MEDIA_PREVIOUS",
    "MEDIA_REWIND", "MEDIA_FAST_FORWARD", "DEL", "ENTER",
})
APPS = frozenset({"youtubetv"})       # only launches known to work (echo_tv: TCL deep link, onn key sequence)
APP_NAMES = {
    "com.netflix.ninja": "Netflix", "com.google.android.youtube.tv": "YouTube",
    "com.google.android.youtube.tvunplugged": "YouTube TV", "com.spotify.tv.android": "Spotify",
    "com.google.android.apps.tv.launcherx": "Home screen", "com.google.android.tvlauncher": "Home screen",
    "com.google.android.apps.tv.dreamx": "Screensaver", "com.amazon.amazonvideo.livingroom": "Prime Video",
    "com.disney.disneyplus": "Disney+", "com.hulu.livingroomplus": "Hulu", "com.wbd.stream": "Max",
    "com.plexapp.android": "Plex", "org.jellyfin.androidtv": "Jellyfin", "com.tcl.tvinput": "TV input",
}
MAX_TEXT = 60
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


class TVError(Exception):
    """A failure with a short reply for the phone and an HTTP status."""

    def __init__(self, status, reply, body=None):
        super().__init__(reply)
        self.status, self.reply, self.body = status, reply, body


# TV wake guard: only Power or Home may wake a sleeping TV. Every other key (and typed text)
# first reads the TV's state fresh from HA and is refused, untouched, unless the TV is "on". A failed read fails closed.
WAKE_KEYS = frozenset({"HOME", "POWER"})


def _refusal(name, st):
    if st in ("off", "standby"):
        reason, msg = "asleep", "TV is off. Press Power or Home to wake it."
    elif st == "unavailable":
        reason, msg = "unavailable", f"The {name} is not on the network. Power may not wake it."
    else:
        reason, msg = "unknown", f"Cannot tell if the {name} is on, so nothing was sent. Press Power or Home to wake it."
    return TVError(409, msg, {"ok": False, "reason": reason, "message": msg, "reply": msg})


class HA:
    """Minimal HA REST client with short timeouts; the token is read per call and never logged."""

    def __init__(self, url, token_fn, timeout=4.0):
        self.url, self.token_fn, self.timeout = url.rstrip("/"), token_fn, timeout

    def _req(self, path, payload=None, timeout=None):
        tok = self.token_fn()
        if not tok:
            raise TVError(503, "Home Assistant is not set up on this computer.")
        req = urllib.request.Request(self.url + path, data=None if payload is None else json.dumps(payload).encode(),
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            return json.loads(r.read() or b"null")

    def service(self, domain, service, data, response=False):
        return self._req(f"/api/services/{domain}/{service}", data)

    def state(self, entity):
        return self._req(f"/api/states/{entity}")


def app_label(app_id):
    if not app_id:
        return ""
    a = str(app_id)
    return APP_NAMES.get(a, a.rsplit(".", 1)[-1][:24] if "." in a else a[:24])


class TVRemote:
    """All calls are sync (each request has its own server thread). Raises TVError with a phone-ready reply."""

    def __init__(self, ha, tv_mod=None, log=lambda m: None, max_inflight=4):
        self.ha, self.tvm, self.log = ha, tv_mod, log
        self.inflight = threading.BoundedSemaphore(max_inflight)   # TV calls never use up the server's threads
        self.yt_lock = threading.Lock()                             # one onn YouTube TV sequence at a time
        self.tv = tv_mod.TV(ha, log=log) if tv_mod else None

    @staticmethod
    def pick(tv):
        if not isinstance(tv, str) or tv not in TVS:
            raise TVError(400, "Unknown TV.")
        return TVS[tv]

    def _call(self, tv, fn):
        t = self.pick(tv)
        if not self.inflight.acquire(blocking=False):
            raise TVError(429, "Too many presses at once.")
        try:
            return fn(t)
        except TVError:
            raise
        except urllib.error.HTTPError as e:     # HA answered with an error: the TV's connection is down
            self.log(f"tv {tv}: HA {e.code}")
            raise TVError(502, f"The {t['name']} is off or not answering.")
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.log(f"tv {tv}: {type(e).__name__}")
            raise TVError(504, "Home Assistant did not answer.")
        finally:
            self.inflight.release()

    def _guard(self, t):
        """Raise a refusal unless the TV's remote entity reads 'on' right now (fresh read, never cached)."""
        try:
            st = str((self.ha.state(t["remote"]) or {}).get("state") or "unknown")
        except Exception as e:  # noqa: BLE001  fail closed
            self.log(f"tv {t['name']}: guard read failed ({type(e).__name__})")
            st = "unknown"
        if st != "on":
            raise _refusal(t["name"], st)

    def key(self, tv, key):
        if not isinstance(key, str) or key not in KEYS:
            raise TVError(400, "That key is not allowed.")

        def send(t):
            if key not in WAKE_KEYS:
                self._guard(t)
            return self.ha.service("remote", "send_command", {"entity_id": t["remote"], "command": key})
        self._call(tv, send)
        return {"ok": True}

    def text(self, tv, text):
        s = _CTRL.sub("", str(text or ""))[:MAX_TEXT]
        if not s.strip():
            raise TVError(400, "Nothing to type.")
        # the integration passes "text:..." to androidtvremote2.send_text (types into the focused field)
        def send(t):
            self._guard(t)
            return self.ha.service("remote", "send_command", {"entity_id": t["remote"], "command": "text:" + s})
        self._call(tv, send)
        return {"ok": True}

    def power(self, tv, on):
        svc = "turn_on" if on else "turn_off"
        self._call(tv, lambda t: self.ha.service("remote", svc, {"entity_id": t["remote"]}))
        if on and tv == "tcl":
            return {"ok": True, "reply": "Power on sent. A fully switched-off TV may not wake over the network."}
        return {"ok": True, "reply": ("Power on sent." if on else "Power off sent.")}

    def app(self, tv, app):
        if not isinstance(app, str) or app not in APPS:
            raise TVError(400, "That app is not available here.")
        if self.tv is None:
            raise TVError(503, "The TV app launcher is not loaded.")
        if tv == "onn":     # about 15-25 s of key presses: hold the lock, refuse a second one
            if not self.yt_lock.acquire(blocking=False):
                raise TVError(409, "Already opening YouTube TV on the second TV.")
            try:
                reply = self._call(tv, lambda t: self.tv.handle("tv.youtube", {"targets": [t["remote"]]}))
            finally:
                self.yt_lock.release()
        else:
            reply = self._call(tv, lambda t: self.tv.handle("tv.youtube", {"targets": [t["remote"]]}))
        ok = reply == "Okay."
        return {"ok": ok, "reply": "Opening YouTube TV." if ok else reply}

    def state(self, tv):
        def read(t):
            r = self.ha.state(t["remote"]) or {}
            try:
                p = self.ha.state(t["player"]) or {}
            except urllib.error.HTTPError:
                p = {}
            st = str(r.get("state") or "unknown")
            pa = p.get("attributes") or {}
            app = pa.get("app_id") or (r.get("attributes") or {}).get("current_activity")
            out = {"tv": tv, "state": st, "on": st == "on", "app": app_label(app) if st == "on" else ""}
            if isinstance(pa.get("volume_level"), (int, float)):
                out["vol"] = round(pa["volume_level"] * 100)
            if isinstance(pa.get("is_volume_muted"), bool):
                out["muted"] = pa["is_volume_muted"]
            return out
        return self._call(tv, read)


def load(listener_dir, url=None, token_fn=pr_home.ha_token, log=lambda m: None):
    """The remote, with echo_tv imported read-only for YouTube TV; the keys still work without it."""
    import importlib
    import sys
    if listener_dir not in sys.path:
        sys.path.insert(1, listener_dir)
    try:
        tvm = importlib.import_module("echo_tv")
    except Exception as e:  # noqa: BLE001
        log(f"tv: echo_tv not loaded ({type(e).__name__}); app launch off")
        tvm = None
    return TVRemote(HA(url or pr_home.HA_URL, token_fn), tvm, log=log)
