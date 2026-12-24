#!/usr/bin/env python3
"""TV voice control for the Echo Show 5: one or two Android TV Remote devices, through HA REST.

Default target = the TCL (a plain "TV" means TCL). "the onn box / Google TV box / streaming box" = onn.
Both named, or "all TVs" / "both TVs" = both. Only full-phrase commands match (fullmatch), so TV chatter
("the TV is too loud", "is the TV on") never routes here.
    "turn on the TV", "turn off the TV", "open YouTube TV", "turn on the TV and go to YouTube TV",
    "pause the TV", "mute the TV", "TV volume up/down", "TV home"
HA calls: remote.turn_on/turn_off, remote.turn_on with activity https://tv.youtube.com, remote.send_command.
The old Cast entities (media_player.living_room_tv, media_player.google_tv) are NOT used.
ECHO_TV=off turns it off in the listener. Tests: python3 test_tv.py
"""
from __future__ import annotations

import os
import re
import socket
import time
from urllib.parse import quote

import echo_tv_play
import echo_tv_screen
import voice_commands

TCL = os.environ.get("ECHO_TV_REMOTE", "remote.living_room_tv")
ONN = os.environ.get("ECHO_TV_BOX_REMOTE", "remote.tv_box")
ONE = os.environ.get("ECHO_TV_ONE") == "on"      # one TV in the house: every name for a TV means that one
YT_URL = "https://tv.youtube.com"
# The onn ignores https://tv.youtube.com (stays on launcher). Working method (3/3 live): HOME, HOME,
# DOWN x3, RIGHT, DPAD_CENTER -> app_id com.google.android.youtube.tvunplugged. (name, seconds to wait after)
ONN_YT_KEYS = (("HOME", 3), ("HOME", 2), ("DPAD_DOWN", 1), ("DPAD_DOWN", 1), ("DPAD_DOWN", 1), ("DPAD_RIGHT", 1), ("DPAD_CENTER", 0))
YT_APP = "com.google.android.youtube.tvunplugged"
YT_FAIL = "Sorry, I could not open YouTube TV on the Google TV box."


def onn_yt_keys():
    """The key sequence; env ECHO_ONN_YT_KEYS (comma list, e.g. HOME,HOME,DPAD_DOWN,DPAD_CENTER) overrides it, no code change."""
    raw = os.environ.get("ECHO_ONN_YT_KEYS", "").strip()
    if not raw:
        return ONN_YT_KEYS
    names = [k.strip().upper() for k in raw.split(",") if k.strip()]
    return tuple((k, 3 if k == "HOME" else 1) for k in names[:-1]) + ((names[-1], 0),) if names else ONN_YT_KEYS


TV_INTENTS = frozenset({"tv.power_on", "tv.power_off", "tv.youtube", "tv.key", "tv.open", "tv.search"})

# Apps on the TCL (link tests with screenshots, 2026-12-03). search None = the app ignored every search link tried.
# profile = the app can stop at "Who's watching?"; the user says "TV okay" (we cannot see the screen, so never press blind).
APPS = {  # key: (spoken names regex, name in replies, open link, search link, profile)
    "yttv": (r"you ?tube tv", "YouTube TV", YT_URL, YT_URL + "/search?q={}", False),
    "youtube": (r"you ?tube", "YouTube", "https://www.youtube.com", "https://www.youtube.com/results?search_query={}", True),
    "netflix": (r"net ?flix", "Netflix", "https://www.netflix.com/browse", None, True),
    "prime": (r"(?:amazon )?prime(?: video)?|amazon(?: video)?", "Prime Video", "https://app.primevideo.com",
              "https://app.primevideo.com/search?phrase={}", True),
    "disney": (r"disney(?: plus)?", "Disney Plus", "https://www.disneyplus.com", "https://www.disneyplus.com/search?q={}", True),
    "peacock": (r"peacock", "Peacock", "https://www.peacocktv.com/deeplink?", None, True),
    "appletv": (r"apple tv(?: plus)?", "Apple TV", "https://tv.apple.com", "https://tv.apple.com/search?term={}", False),
    "spotify": (r"spotify", "Spotify", "spotify:", "spotify:search:{}", False),
}
APPLE_APP = "com.apple.atve.androidtv.appletv"
APPLE_LOAD_S = 12
SCREENSAVER_APP = "com.google.android.apps.tv.dreamx"  # TCL art screensaver: a launch opens behind it
PROFILE_HINT = " If it asks who is watching, say TV okay."

_ONN_N = r"(?:onn(?: 4k)?(?: (?:tv|box|streaming (?:box|device)))?|(?:google|android) tv(?: box| streamer)?|streaming (?:box|device|stick))"
_ALL_N = r"(?:(?:all|both)(?: of)?(?: the| my)? (?:tvs|televisions|tv boxes|screens)|every tv)"
_TCL_N = r"(?:tcl(?: tv)?|tv|television|living room tv|living room television|main tv)"
_NOUN = r"(?P<tgt>" + _ALL_N + "|" + _ONN_N + "|" + _TCL_N + r")"
_BOTH = r"(?P<both>(?:the )?" + _TCL_N + r" and (?:the )?" + _ONN_N + r"|(?:the )?" + _ONN_N + r" and (?:the )?" + _TCL_N + r")"
_TGT = r"(?:the |my )?(?:" + _BOTH + "|" + _NOUN + ")"
_YT = r"you ?tube tv"
_P = r"(?:please )?"
_END = r"(?: please)?(?: in the living room)?"

_R = lambda *ps: [re.compile(p) for p in ps]  # noqa: E731
_YOUTUBE = _R(
    _P + r"(?:open|launch|start|watch|put on|play|go to|switch to|fire up|bring up|pull up|show)(?: me)? " + _YT + r"(?: on " + _TGT + r")?" + _END,
    _P + r"(?:open|launch|start|put on|fire up) " + _TGT + r" (?:to|on|and go to) " + _YT + _END,
    _P + r"(?:turn|switch|power) on " + _TGT + r" and (?:go to|open|launch|put on|watch|start|switch to) " + _YT + _END,
    _P + r"(?:turn|switch|power) on " + _TGT + r" (?:to|and put on) " + _YT + _END,
    _P + r"(?:turn|switch|power) on " + _YT + r" on " + _TGT + _END,
)
_ON = _R(
    _P + r"(?:turn|switch|power) on " + _TGT + _END,
    _P + r"(?:turn|switch|power) " + _TGT + r" on" + _END,
    _P + r"wake(?: up)? " + _TGT + _END,
)
_OFF = _R(
    _P + r"(?:turn|switch|power|shut) off " + _TGT + _END,
    _P + r"(?:turn|switch|power|shut) " + _TGT + r" off" + _END,
    _P + r"shut down " + _TGT + _END,
)
_KEYS = [  # (regexes, HA key command)
    (_R(_P + r"(?:pause|resume|unpause)(?: the| my)? " + _TGT + _END), "MEDIA_PLAY_PAUSE"),
    (_R(_P + r"(?:mute|unmute)(?: the| my)? " + _TGT + _END), "MUTE"),
    (_R(_P + r"(?:turn up|raise|increase)(?: the| my)? " + _TGT + r"(?: volume)?" + _END,
        _P + r"(?:turn|make|put) " + _TGT + r" (?:up|louder)" + _END,
        _P + r"(?:turn )?(?:the |my )?" + _TGT + r" volume (?:up|higher)" + _END), "VOLUME_UP"),
    (_R(_P + r"(?:turn down|lower|decrease|reduce)(?: the| my)? " + _TGT + r"(?: volume)?" + _END,
        _P + r"(?:turn|make|put) " + _TGT + r" (?:down|quieter|softer)" + _END,
        _P + r"(?:turn )?(?:the |my )?" + _TGT + r" volume (?:down|lower)" + _END), "VOLUME_DOWN"),
    (_R(_P + r"(?:go|send|take) " + _TGT + r" (?:back )?(?:to )?(?:the )?home(?: screen)?" + _END,
        _P + r"(?:go|take me) to (?:the )?" + _TGT + r" home(?: screen)?" + _END,
        _P + r"(?:the )?" + _TGT + r" home(?: screen)?" + _END), "HOME"),
    (_R(_P + r"(?:the )?(?P<tgt>tv) (?:ok|okay|select)", _P + r"(?:select|ok|okay|press ok) on (?:the )?(?P<tgt>tv)"),
     "DPAD_CENTER"),
]

_APP = "(?P<app>" + "|".join(f"(?P<a_{k}>{v[0]})" for k, v in APPS.items()) + ")"
_ON_TV = r"(?P<ontv> on (?:the |my )?(?:living room )?tv)?(?: please)?"
_OPEN = _R(_P + r"(?:open|launch|start|put on|go to|switch to|pull up|bring up)(?: up)? " + _APP + _ON_TV)
_SEARCH = _R(
    _P + r"(?:(?P<play>play|watch|put on)|search for|find|pull up|bring up|show me) (?P<q>.+?) on " + _APP + _ON_TV,
    _P + r"search " + _APP + r" for (?P<q>.+?)" + _ON_TV,
)


def _match_app(t):
    for intent, rs in (("tv.search", _SEARCH), ("tv.open", _OPEN)):
        for r in rs:
            m = r.fullmatch(t)
            if not m:
                continue
            app = next(k for k in APPS if m.group("a_" + k))
            if (app == "spotify" or (app == "youtube" and intent == "tv.open")) and not m.group("ontv"):
                continue  # bare Spotify is the Echo's own music; bare "open YouTube" stays ignored (test_tv.py)
            args = {"targets": [TCL], "app": app}
            if intent == "tv.search":
                args["query"] = m.group("q")
                args["play"] = bool(m.groupdict().get("play"))
            return intent, args
    return None, {}


def app_command(text: str) -> bool:
    """True for an app open/search phrase; the listener gives these priority over the music commands."""
    return match_tv(text)[0] in ("tv.open", "tv.search")


def _targets(m) -> list[str]:
    gd = m.groupdict()
    if ONE:
        return [TCL]
    if gd.get("both"):
        return [TCL, ONN]
    t = gd.get("tgt") or ""
    if re.fullmatch(_ALL_N, t):
        return [TCL, ONN]
    if re.fullmatch(_ONN_N, t):
        return [ONN]
    return [TCL]


def match_tv(text: str):
    t = voice_commands.normalize((text or "").replace(",", " "))
    t = re.sub(r"\b(?:t v|tee ?vee)(s?)\b", r"tv\1", t)  # STT spells TV as "T V" / "T.V." / "tee vee"
    if not t:
        return None, {}
    for r in _YOUTUBE:
        m = r.fullmatch(t)
        if m:
            return "tv.youtube", {"targets": _targets(m)}
    for r in _ON:
        m = r.fullmatch(t)
        if m:
            return "tv.power_on", {"targets": _targets(m)}
    for r in _OFF:
        m = r.fullmatch(t)
        if m:
            return "tv.power_off", {"targets": _targets(m)}
    for rs, key in _KEYS:
        for r in rs:
            m = r.fullmatch(t)
            if m:
                return "tv.key", {"targets": _targets(m), "key": key}
    return _match_app(t)


# TV wake guard: only "turn on", "open YouTube TV" and "home" may wake a sleeping TV.
# Every other key reads the target's state fresh first; an off/asleep/unavailable TV is left alone and the user is told.
WAKE_KEYS = frozenset({"HOME", "POWER"})
NAMES = {TCL: "TV", ONN: "Google TV box"}


def off_reply(names_off, unreadable=()):
    """Spoken reply for the TVs that were skipped."""
    parts = []
    if names_off:
        parts.append("The " + " and the ".join(names_off) + (" is off." if len(names_off) == 1 else " are off."))
    if unreadable:
        parts.append("I can't reach the " + " or the ".join(unreadable) + ".")
    return " ".join(parts)


# Post-wake verify: the TCL goes `unavailable` ~16 s after power off, so remote.turn_on can silently fail.
# After "turn on" / "open YouTube TV": poll the remote entity every VERIFY_STEP_S up to VERIFY_WAIT_S; if not `on`,
# send a Wake-on-LAN magic packet and poll again. "Okay." only once the TV reads `on`. ECHO_TV_VERIFY=off = old behaviour.
# WoL needs the Wi-Fi/Ethernet MAC from ARP (ip neigh, 2026-11-30), NOT the Bluetooth MAC that HA's androidtv_remote
# registry shows (TCL 02:00:00:00:00:11, onn 02:00:00:00:00:21).
WOL_MACS = {TCL: os.environ.get("ECHO_TV_MAC", "02:00:00:00:00:10"), ONN: os.environ.get("ECHO_TV_BOX_MAC", "02:00:00:00:00:20")}
WOL_ADDR = (os.environ.get("ECHO_LAN_BROADCAST", "192.0.2.255"), 9)  # LAN broadcast, UDP port 9
# Unicast copy too. Broadcast still covers a changed lease.
WOL_IPS = {WOL_MACS[TCL]: os.environ.get("ECHO_TV_IP", "192.0.2.31"), WOL_MACS[ONN]: os.environ.get("ECHO_TV_BOX_IP", "192.0.2.32")}
VERIFY_WAIT_S = 15
VERIFY_STEP_S = 1
VERIFY_RESEND_WAIT_S = 40  # extra poll after the second turn_on
# 2026-11-30 test (TCL off 10 min): state `unavailable`, remote.turn_on returned 200 but did nothing for 15 s; one WoL
# packet made HA read `on` ~3 s later. So a TV that reads unavailable/unknown (or an unreadable state) at command time
# gets the WoL packet at once, with the turn_on; off/standby (reachable) keeps turn_on first, WoL after 15 s.
REACHABLE = frozenset({"on", "off", "standby"})


def looking_for(tv, intent, args):
    """The line to say while an autoplay runs (it takes tens of seconds), or None when nothing will be started."""
    if (intent == "tv.search" and args.get("play") and tv.screen is not None and args["app"] in echo_tv_play.APPS
            and echo_tv_play.enabled()):
        return f"Looking for {args['query']}."
    return None


def verify_enabled() -> bool:
    return os.environ.get("ECHO_TV_VERIFY", "on").strip().lower() not in ("0", "off", "false", "no")


def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError("bad MAC")
    return b"\xff" * 6 + raw * 16


def send_wol(mac: str, addr=WOL_ADDR, sock_factory=socket.socket) -> None:
    s = sock_factory(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(magic_packet(mac), addr)
    finally:
        s.close()


def send_wol_all(mac: str, sock_factory=socket.socket) -> None:
    """One wake = the broadcast packet plus a unicast copy to the TV's last-known IP (when known)."""
    send_wol(mac, WOL_ADDR, sock_factory)
    ip = WOL_IPS.get(mac)
    if ip:
        send_wol(mac, (ip, WOL_ADDR[1]), sock_factory)


def not_woke_reply(names):
    return "The " + " and the ".join(names) + " did not wake."


class TV:
    """ha: object with .service(domain, service, data); sync (run via to_thread). Raises on HA failure."""

    def __init__(self, ha, log=None, sleep=time.sleep, wol=None, verify=False, screen=None):
        """verify: post-wake check + WoL. Off by default so other importers (phone-remote pr_tv) keep the old path;
        the listener passes verify=verify_enabled() (ECHO_TV_VERIFY, default on)."""
        self.ha, self.log, self.sleep = ha, log or (lambda m: None), sleep
        self.wol = wol or (lambda mac: send_wol_all(mac))  # late-bound so tests can stub echo_tv.send_wol
        self.verify_on = bool(verify)
        self.screen = screen  # echo_tv_screen.Screen: press OK on a recognised profile picker; None = just say "TV okay"

    def _state(self, ent) -> str:
        """Quiet read for the verify poll: a failed read counts as not on."""
        try:
            return str(((self.ha.state(ent)) or {}).get("state") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _poll(self, pending, out, label, resend=frozenset()):
        """label: str, or {entity: str} for a per-TV label.
        resend: TVs unreachable at command time (HA dropped that turn_on). The first time one reads off/standby it gets
        turn_on again, and the poll runs another VERIFY_RESEND_WAIT_S (after deep sleep WoL only reaches `off`)."""
        i, limit = 0, VERIFY_WAIT_S
        while True:
            for e in list(pending):
                st = self._state(e)
                if st == "on":
                    out[e] = (label.get(e, "woke_first_try") if isinstance(label, dict) else label, i * VERIFY_STEP_S)
                    pending.remove(e)
                elif e in resend and st in ("off", "standby"):
                    resend.remove(e)
                    limit = i * VERIFY_STEP_S + VERIFY_RESEND_WAIT_S
                    self.log(f"tv: {e.split('.')[1]} reachable but off, turn_on sent again")
                    try:
                        self.ha.service("remote", "turn_on", {"entity_id": e})
                    except Exception as ex:  # noqa: BLE001
                        self.log(f"tv: turn_on failed {type(ex).__name__}; verifying")
            if not pending or i * VERIFY_STEP_S >= limit:
                return
            self.sleep(VERIFY_STEP_S)
            i += 1

    def _send_wol(self, ents):
        for e in ents:
            mac = WOL_MACS.get(e)
            if not mac:
                continue
            try:
                self.wol(mac)
            except Exception as ex:  # noqa: BLE001
                self.log(f"tv verify: wol send failed {type(ex).__name__}")

    def _unreachable(self, ent) -> bool:
        """Command-time read: True when the TV is unavailable/unknown or the read fails (turn_on alone cannot wake it)."""
        try:
            st = str(((self.ha.state(ent)) or {}).get("state") or "unknown")
        except Exception as e:  # noqa: BLE001
            self.log(f"tv verify: state read failed {type(e).__name__}")
            return True
        return st not in REACHABLE

    def verify(self, ents, immediate=()) -> dict:
        """{entity: outcome}, outcome in woke_first_try / woke_wol_immediate / woke_wol / failed.
        immediate: TVs that already got a WoL packet with the turn_on. Logs one metadata-only line per TV."""
        pending, out, resend = list(dict.fromkeys(ents)), {}, set(immediate)
        self._poll(pending, out, {e: ("woke_wol_immediate" if e in immediate else "woke_first_try") for e in pending}, resend)
        if pending:
            self._send_wol(pending)  # first packet for reachable TVs, second for unreachable ones
            self._poll(pending, out, "woke_wol", resend)
        for e in pending:
            out[e] = ("failed", None)
        for e, (o, t) in out.items():
            self.log(f"tv verify: {e.split('.')[1]} {o}" + (f" after {t}s" if t is not None else ""))
        return {e: o for e, (o, _) in out.items()}

    def _wake_flow(self, intent, targets) -> str:
        """power_on / youtube with verify: wake all targets, confirm `on` (WoL fallback), then the YouTube step."""
        ents = list(dict.fromkeys(targets))
        if intent == "tv.youtube":
            for ent in ents:
                if ent != ONN:
                    self._end_screensaver(ent)
        immediate = [e for e in ents if self._unreachable(e)]
        self._send_wol(immediate)  # t=0, together with the turn_on below
        for ent in ents:
            data = {"entity_id": ent}
            if intent == "tv.youtube" and ent != ONN:
                data["activity"] = YT_URL
            try:
                self.ha.service("remote", "turn_on", data)
            except Exception as e:  # noqa: BLE001  (unavailable TV may make HA refuse; verify + WoL decides)
                self.log(f"tv: turn_on failed {type(e).__name__}; verifying")
        res = self.verify(ents, immediate)
        failed = [NAMES.get(e, "TV") for e in ents if res[e] == "failed"]
        woke = [e for e in ents if res[e] != "failed"]
        if intent == "tv.youtube":
            for ent in woke:
                if ent == ONN:
                    self.sleep(2)
                    if not (self._onn_yt(ent) or self._onn_yt(ent)):
                        self.log("tv: onn YouTube TV did not open after retry")
                        return YT_FAIL + ((" " + not_woke_reply(failed)) if failed else "")
                elif res[ent] in ("woke_wol", "woke_wol_immediate"):  # first turn_on (with the link) hit a sleeping TV; launch again
                    self.ha.service("remote", "turn_on", {"entity_id": ent, "activity": YT_URL})
        if failed:
            return ("Okay. " if woke else "") + not_woke_reply(failed)
        return "Okay."

    def _awake(self, ent):
        """True / False / None (read failed). Fresh read of the remote entity, never cached."""
        try:
            st = str(((self.ha.state(ent)) or {}).get("state") or "unknown")
        except Exception as e:  # noqa: BLE001
            self.log(f"tv: wake-guard read failed: {type(e).__name__}")
            return None
        return st == "on" if st in ("on", "off", "standby", "unavailable") else None

    def _end_screensaver(self, ent):
        """An app launched while the screensaver is up stays hidden behind it: press HOME first."""
        try:
            attrs = ((self.ha.state(ent)) or {}).get("attributes") or {}
        except Exception as e:  # noqa: BLE001
            self.log(f"tv: screensaver check failed {type(e).__name__}")
            return
        if attrs.get("current_activity") == SCREENSAVER_APP:
            self.log("tv: screensaver up, HOME first")
            self.ha.service("remote", "send_command", {"entity_id": ent, "command": "HOME"})
            self.sleep(2)

    def _app_flow(self, intent, args) -> str:
        """Open an app on the TCL, or its search, or (play/watch/put on) start the top result.
        Says "Playing" only when the TV's media session reports it."""
        _, name, home, search, profile = APPS[args["app"]]
        if self.verify_on and self._state(TCL) != "on":
            woke = self._wake_flow("tv.power_on", [TCL])
            if woke != "Okay.":
                return woke
            self.sleep(3)
        self._end_screensaver(TCL)
        hint = PROFILE_HINT if profile else ""
        q = args.get("query")
        apple = bool(q) and args["app"] == "appletv"
        if apple:  # start from home so typed text does not append to an old search
            self.ha.service("remote", "send_command", {"entity_id": TCL, "command": "HOME"})
            self.sleep(3)
        link = search.format(quote(q, safe="")) if q and search else home
        want = bool(args.get("play")) and bool(q)
        play = (want and self.screen is not None and args["app"] in echo_tv_play.APPS and echo_tv_play.enabled()
                and self.screen.stop_app(echo_tv_play.APPS[args["app"]][0]))
        if apple and self.screen is not None:  # it keeps the last search and typed text would stack on it
            self.screen.stop_app(APPLE_APP)
        self.ha.service("remote", "turn_on", {"entity_id": TCL, "activity": link})
        if self._pick_profile(args["app"]):
            hint = ""
        if not q:
            return f"Opening {name}." + hint
        if not search:
            return f"I can't search {name} by voice yet. I opened it." + hint
        if apple:  # its link only opens an empty search box
            self.sleep(APPLE_LOAD_S)
            st = self.ha.state(TCL) or {}
            if (st.get("attributes") or {}).get("current_activity") != APPLE_APP:
                return f"Sorry, I could not search {name}."
            self.ha.service("remote", "send_command", {"entity_id": TCL, "command": "text:" + q})
        if play:
            ok, title = echo_tv_play.play_top(args["app"], q, self.screen, self._press, self.log)
            if ok:
                self.log(f"tv play: {args['app']} playing")
                return f"Playing {title} on {name}." if title else f"Playing the top result for {q} on {name}."
            return f"I searched {name} for {q} but could not start it."
        if want and self.screen is not None:  # without a screen reader (phone-remote) keep the plain search reply
            if args["app"] in echo_tv_play.APPS and echo_tv_play.enabled():
                return f"I searched {name} for {q} but could not start it." + hint
            return f"I can't start {name} by voice yet. I searched it for {q}." + hint
        return f"Searching {name} for {q}." + hint

    def _press(self, key):
        self.ha.service("remote", "send_command", {"entity_id": TCL, "command": key})

    def _pick_profile(self, app) -> bool:
        """Press OK only when the screen shows our profile highlighted AND that app is still in front."""
        if self.screen is None or app not in echo_tv_screen.PICKER_APPS or not self.screen.wait_picker(app):
            return False
        attrs = (self.ha.state(TCL) or {}).get("attributes") or {}
        if attrs.get("current_activity") != echo_tv_screen.PICKER_APPS[app]:
            return False
        self.ha.service("remote", "send_command", {"entity_id": TCL, "command": "DPAD_CENTER"})
        self.log(f"tv screen: {app} profile picked")
        return True

    def handle(self, intent, args) -> str:
        if intent in ("tv.open", "tv.search"):
            return self._app_flow(intent, args)
        if intent in ("tv.power_on", "tv.youtube") and self.verify_on:
            return self._wake_flow(intent, args.get("targets") or [TCL])
        off, unread, sent = [], [], 0
        for ent in args.get("targets") or [TCL]:
            if intent == "tv.key" and args.get("key") not in WAKE_KEYS:
                aw = self._awake(ent)
                if aw is not True:
                    (unread if aw is None else off).append(NAMES.get(ent, "TV"))
                    continue
            sent += 1
            if intent == "tv.power_on":
                self.ha.service("remote", "turn_on", {"entity_id": ent})
            elif intent == "tv.power_off":
                self.ha.service("remote", "turn_off", {"entity_id": ent})
            elif intent == "tv.youtube" and ent == ONN:
                self.ha.service("remote", "turn_on", {"entity_id": ent})  # wake; no-op when already on
                self.sleep(2)
                if not (self._onn_yt(ent) or self._onn_yt(ent)):  # one retry from HOME
                    self.log("tv: onn YouTube TV did not open after retry")
                    return YT_FAIL
            elif intent == "tv.youtube":
                self.ha.service("remote", "turn_on", {"entity_id": ent, "activity": YT_URL})
            elif intent == "tv.key":
                self.ha.service("remote", "send_command", {"entity_id": ent, "command": args["key"]})
        if off or unread:
            return ("Okay. " if sent else "") + off_reply(off, unread)
        return "Okay."

    def _onn_yt(self, ent) -> bool:
        for key, wait in onn_yt_keys():
            self.ha.service("remote", "send_command", {"entity_id": ent, "command": key})
            self.sleep(wait)
        for _ in range(3):  # ~6 s for the app id to settle
            self.sleep(2)
            try:
                st = self.ha.state(ent)
                if ((st or {}).get("attributes") or {}).get("current_activity") == YT_APP:
                    return True
            except Exception as e:  # state read failing is not a reason to fail the command
                self.log(f"tv: onn state read failed: {type(e).__name__}")
                return True
        return False
