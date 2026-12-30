"""Spotify on the Echo Show 5, played in the BACKGROUND behind WallPanel.

Why: the Spotify app in front (its Now Playing view, Canvas loops, video podcasts) starves the
Echo's CPU, and the SPI mic driver then panicked the kernel. The listener's mic
guard therefore stops the mic whenever another app is in front, so voice is dead while Spotify
is shown. Played in the background, Spotify only decodes audio (measured: see README), WallPanel
stays in front and the mic stays on, so "Hey Jarvis, pause" keeps working.

Control paths (official only):
  * Android media keys via `input keyevent` (MEDIA_PLAY/PAUSE/NEXT/PREVIOUS, ~2 s each on the
    Echo). Needs nothing; works now.
  * "play <something>":
      - Spotify Web API (PKCE, client id only; spotify_host.py holds that code) aimed at the
        Echo's own Spotify Connect device "Echo Show 5", when the developer app is set up.
        No UI is shown.
      - otherwise Android's MEDIA_PLAY_FROM_SEARCH intent to com.spotify.music (the intent
        Google Assistant uses). Spotify may come to the front for a moment; we wait until it
        plays and put WallPanel back in front (REORDER_TO_FRONT), so the mic guard resumes.

Public functions return a short sentence for the screen or the voice, or raise SpotifyError.
"""
from __future__ import annotations

import os
import re
import subprocess
import time

SERIALS = (os.environ.get("ECHO_SERIAL_USB", "ECHOUSBSERIAL"),
           os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555"))
PKG = "com.spotify.music"
SPOTIFY_ACT = PKG + "/.MainActivity"
WALLPANEL_ACT = "xyz.wallpanel.app/.ui.activities.BrowserActivityNative"
ECHO_DEVICE_NAME = os.environ.get("ECHO_SPOTIFY_DEVICE", "Echo Show 5")   # its Connect name
PLAYING, PAUSED = 3, 2


class SpotifyError(Exception):
    """Has a speakable message."""


# ------------------------------------------------------------------ adb plumbing (mockable)
def _sh(script: str, timeout=8.0) -> str:
    """One adb shell round trip, USB first, then Wi-Fi. Tests replace this function."""
    last = None
    for s in SERIALS:
        try:
            r = subprocess.run(["adb", "-s", s, "shell", script], capture_output=True, text=True,
                               timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            last = e
            continue
        if r.returncode == 0:
            return r.stdout
        last = r.stderr
    raise SpotifyError("The Echo is not reachable.") from (last if isinstance(last, Exception) else None)


def _sleep(s):
    time.sleep(s)


_clock = time.monotonic


def session() -> dict | None:
    """Spotify's media session: {state, title, item} or None when Spotify is not running."""
    return parse_session(_sh("dumpsys media_session"))


def parse_session(out: str) -> dict | None:
    """`dumpsys media_session` text -> Spotify's {state, title, item}, or None."""
    # the session's own block starts "    <tag> com.spotify.music/<tag> (userId=0)"; an earlier
    # "Media button session is com.spotify.music/..." line must not be taken for it
    m0 = re.search(r"\n {4}\S+ " + re.escape(PKG) + r"/\S+ \(userId=", out)
    if not m0:
        return None
    blk = out[m0.end():m0.end() + 4000]
    nxt = re.search(r"\n {4}\S+ \S+/\S+ \(userId=", blk)
    if nxt:
        blk = blk[:nxt.start()]
    m = re.search(r"state=PlaybackState \{state=(\d+)", blk)
    item = re.search(r"active item id=(-?\d+)", blk)
    desc = re.search(r"description=(.*)", blk)
    return {"state": int(m.group(1)) if m else None,
            "item": int(item.group(1)) if item else None,
            "title": desc.group(1).strip() if desc else ""}


def wallpanel_front() -> bool:
    return "xyz.wallpanel.app/" in _sh("dumpsys activity activities | grep -m1 mResumedActivity")


def front_wallpanel():
    _sh(f"am start -n {WALLPANEL_ACT} -f 0x00020000")   # REORDER_TO_FRONT: same page, no 2nd copy


def _wait(pred, timeout, step=0.5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        _sleep(step)
    return None


def ensure_running(timeout=12.0) -> dict:
    """Start Spotify if it is not running (Android may kill it under memory pressure), then put
    WallPanel back in front. -> its session."""
    s = session()
    if s:
        return s
    _sh(f"am start -n {SPOTIFY_ACT}")
    s = _wait(session, timeout)
    front_wallpanel()
    if not s:
        raise SpotifyError("Spotify did not start on the Echo.")
    return s


def _label(title: str) -> str:
    """'The Wave, Jungle, The Wave' (title, artist, album) -> 'The Wave by Jungle'. Split from
    the right: titles with commas ('Someday, Somewhere') are more common than such albums."""
    parts = [p.strip() for p in title.rsplit(", ", 2)]
    if len(parts) >= 2 and parts[0]:
        return f"{parts[0]} by {parts[1]}"
    return title or "Spotify"


# Media keys go to the media-button session (Spotify). `cmd media_session dispatch` is faster
# (0.02 s) but fails with "packageName may not be empty" (exit 255) when adbd runs as root, as it
# does on this Echo; `input keyevent` works as root and takes ~2 s (it starts a Java process).
KEYCODES = {"play": 126, "pause": 127, "next": 87, "previous": 88}


def _key(k: str):
    _sh(f"input keyevent {KEYCODES[k]}")


# Fast path: play/pause/next/previous through the Web API on the Echo's own Connect device,
# ~0.1-0.35 s, instead of `input keyevent` (~2 s each; "next" was two of them, "open Spotify" took 3.6 s).
# Used only when the Echo IS Spotify's active device, so playback on a phone is never moved to the Echo;
# anything else (no Web API set up, the app asleep, another device active, an error) falls back to the
# media keys below. ECHO_SPOTIFY_API_CONTROLS=0 turns it off.
API_CONTROLS = os.environ.get("ECHO_SPOTIFY_API_CONTROLS", "1").lower() not in ("0", "off", "false", "no")


def _api_control(action: str):
    """-> a sentence when the Web API did `action` on the Echo's device, None to fall back to keys."""
    if not API_CONTROLS:
        return None
    sh = _api()
    if sh is None:
        return None
    try:
        st = sh._api("GET", "/me/player", {"additional_types": "episode"}) or {}
        dev = st.get("device") or {}
        if dev.get("name") != ECHO_DEVICE_NAME or not dev.get("id"):
            return None
        q = {"device_id": dev["id"]}
        if action == "play":
            if not st.get("is_playing"):
                sh._api("PUT", "/me/player/play", q)
            it = st.get("item") or {}
            who = ", ".join(a.get("name", "") for a in it.get("artists") or []) or \
                (it.get("show") or {}).get("name", "")
            return f"Playing {it['name']} by {who}." if it.get("name") and who else "Playing."
        if action == "pause":
            if st.get("is_playing"):
                sh._api("PUT", "/me/player/pause", q)
            return "Paused."
        if action in ("next", "previous"):
            sh._api("POST", "/me/player/" + action, q)
            return "Next song." if action == "next" else "Going back."
    except Exception:
        return None
    return None


# ------------------------------------------------------------------ public API
def resume() -> str:
    """'open Spotify' / 'resume': play in the background; WallPanel and the mic stay in front."""
    fast = _api_control("play")
    if fast:
        return fast
    ensure_running()
    _key("play")
    s = _wait(lambda: (lambda x: x if x and x["state"] == PLAYING else None)(session()), 15.0)   # cold: ~10 s measured
    if not wallpanel_front():
        front_wallpanel()
    if not s:
        raise SpotifyError("Spotify did not start playing.")
    return "Playing " + _label(s["title"]) + "."


def pause() -> str:
    if _api_control("pause"):
        return "Paused."
    _key("pause")
    return "Paused."


def next_track() -> str:
    if _api_control("next"):
        return "Next song."
    _key("next")
    return "Next song."


def previous_track() -> str:
    if _api_control("previous"):
        return "Going back."
    _key("previous")
    return "Going back."


def now_playing() -> str:
    s = session()
    if not s or not s["title"]:
        return "Nothing is playing."
    return ("Playing " if s["state"] == PLAYING else "Paused on ") + _label(s["title"]) + "."


def playing() -> bool:
    try:
        s = session()
    except SpotifyError:
        return False
    return bool(s and s["state"] == PLAYING)


def _api():
    """spotify_host's Web API code, aimed at the Echo's own Connect device; None if not set up."""
    try:
        import spotify_host as sh
    except ImportError:
        return None
    if not sh.configured():
        return None
    sh.DEVICE_NAME = ECHO_DEVICE_NAME
    return sh


SEARCH_WATCH_S = float(os.environ.get("ECHO_SPOTIFY_SEARCH_WATCH", "90"))
CONNECT_WAIT_S = float(os.environ.get("ECHO_SPOTIFY_CONNECT_WAIT_S", "6"))    # wait this long for the Echo's player to come online

OFFLINE = ("The Echo's Spotify player is not online.", "The Echo's Spotify player is not running.")     # as spotify_host says it


def _keep_dashboard_front():
    """Spotify's window can come up after WallPanel was raised. In front it would keep the microphone off while the music plays."""
    try:
        if not wallpanel_front():
            front_wallpanel()
    except SpotifyError:
        pass                                           # the music plays already: that is the answer


def _play_online(sh, query, raw, opened):
    """sh.play(), waiting up to CONNECT_WAIT_S while Spotify does not list the Echo's player. An idle Spotify app drops off that list
    although it keeps running, and comes back some moments after it is opened. `opened`: it was opened just now.
    -> what to say, or None when the player stayed offline."""
    import inspect
    kw = {"raw": raw} if "raw" in inspect.signature(sh.play).parameters else {}
    t0, tries, why = _clock(), 0, ""
    while True:
        tries += 1
        try:
            reply = sh.play(query, **kw)               # no UI on the Echo at all
        except sh.SpotifyError as e:
            why = str(e)
            if why not in OFFLINE:                     # compared whole: another answer can contain what was asked for, and that is never logged
                raise
        else:
            if opened:
                _keep_dashboard_front()
            if tries > 1:
                log(f"spotify: player online after {_clock() - t0:.1f} s ({tries} tries)")
            return reply
        if _clock() - t0 >= CONNECT_WAIT_S:
            log(f"spotify: {why} Gave up after {_clock() - t0:.1f} s ({tries} tries); showing the search")
            return None
        if not opened:
            opened = True
            log(f"spotify: {why} Opening the app")
            _sh(f"am start -n {SPOTIFY_ACT}")
            _sleep(1.0)
            front_wallpanel()
        else:
            _sleep(0.5)


def play(query: str | None = None, raw: str | None = None) -> str:
    """'play <query>'. With the Web API set up: plays on the Echo's own Connect device, no UI, and
    returns what to SAY: 'Playing The Marla Quill Show, the latest episode.' or a short question
    ('Did you mean ..., or ...?') when the match is unsure. `raw` is the whole transcript (the
    listener's own query has lost digits and apostrophes).
    Without the Web API, or for what Spotify does not let the app open (Discover Weekly and other
    Spotify-made playlists): Spotify's search for <query> is shown on the Echo (Android's
    MEDIA_PLAY_FROM_SEARCH intent; this Spotify version shows results and does not autoplay, tested
    2026-11-23). A watcher thread puts WallPanel back in front as soon as a tapped result starts
    playing, so the mic guard resumes the mic; after SEARCH_WATCH_S seconds it gives up."""
    if not query or not query.strip():
        return resume()
    before = session()
    opened = before is None
    if opened:
        before = ensure_running()
    sh = _api()
    note = ""
    if sh is not None:
        try:
            reply = _play_online(sh, query, raw, opened)
            if reply is not None:
                return reply
        except getattr(sh, "Unsupported", ()) as e:
            note = str(e) + " "
        except sh.SpotifyError as e:
            raise SpotifyError(str(e))
    q = re.sub(r"\s+(?:on|from) spotify$", "", query.strip(), flags=re.I)
    q = re.sub(r"[^\w ,.&-]", "", q)      # nothing that could break the shell quoting
    # SINGLE_TOP|NEW_TASK: with only NEW_TASK a running Spotify is raised and the intent dropped
    _sh("am start -a android.media.action.MEDIA_PLAY_FROM_SEARCH -p " + PKG +
        " -f 0x30000000 --es query '" + q + "'")
    _start_watch(before)
    return f"{note}Here is Spotify's search for {q}. Tap one to play."


def followup(text: str) -> str | None:
    """Call with every utterance BEFORE normal routing. Answers a pending 'Did you mean A or B?'
    ('the podcast', 'the second one', 'yes') or corrects the last pick ('no, the other one',
    'not that', 'no, I meant the podcast') -> the sentence to say; None when the utterance is not a
    follow-up (route it as usual). Cheap when nothing is pending: no network, no adb."""
    try:
        import spotify_host as sh
    except ImportError:
        return None
    if not hasattr(sh, "followup") or not sh.pending():
        return None
    sh.DEVICE_NAME = ECHO_DEVICE_NAME
    try:
        return sh.followup(text)
    except sh.SpotifyError as e:
        raise SpotifyError(str(e))


def pending() -> str | None:
    """'question' / 'correctable' / None (see spotify_host.pending)."""
    try:
        import spotify_host as sh
        return sh.pending() if hasattr(sh, "pending") else None
    except ImportError:
        return None


def _start_watch(before):
    import threading

    def started():
        s = session()
        if s and s["state"] == PLAYING and (s["item"] != before.get("item")
                                            or s["title"] != before.get("title")
                                            or before.get("state") != PLAYING):
            return s
        return None

    def run():
        try:
            if _wait(started, SEARCH_WATCH_S, step=2.0):
                _sleep(1.5)
                if not wallpanel_front():
                    front_wallpanel()      # mic guard resumes the mic within ~3 s
        except Exception:
            pass
    t = threading.Thread(target=run, name="spotify-search-watch", daemon=True)
    t.start()
    return t


def show_app() -> bool:
    """Bring the Spotify app itself to the front (browsing). The listener's mic guard stops the
    mic while it is in front; 'go home' or the Home button brings WallPanel back."""
    try:
        _sh(f"am start -n {SPOTIFY_ACT}")
        return True
    except SpotifyError:
        return False


# ------------------------------------------------------------------ the video player, the dashboard, rotation
# Spotify shows video podcasts on the Echo (Settings > Content and display > "Other videos" ON, quality
# 480p; the owner's choices, never changed here) in a full-screen LANDSCAPE player, reached by tapping the
# cover art on the mini player ("Now Playing bar") of the main screen. An audio episode opens Spotify's
# PORTRAIT Now Playing instead, and Spotify flips the display to portrait and resets
# accelerometer_rotation to 1; the display then stayed rotated after WallPanel came back. Hence:
#   show_video()          'show the video': Spotify in front, the video player for the current episode
#   return_to_dashboard() 'back to the dashboard' and the automatic return: WallPanel in front, rotation fixed
#   rotation_guard()      WallPanel in front but the display not 960x480 ROTATION_0 -> lock landscape again
#   watch_tick()          one adb call per tick: the automatic return while a video is shown, else the
#                         rotation check (every ROTATION_CHECK_S seconds)
# The listener's mic guard keeps the mic OFF while Spotify is in front (kernel-panic protection), so no
# voice command is heard during a video: the way back is the automatic return, a tap on the Echo, or
# `python3 spotify_echo.py dashboard` on the host.
import threading

def _envf(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


VIDEO_IDLE_S = _envf("ECHO_VIDEO_IDLE_S", 120)        # paused/ended/nothing playing this long -> dashboard (0 = off)
VIDEO_CAP_S = _envf("ECHO_VIDEO_CAP_S", 3 * 3600)     # since 'show the video', and paused -> dashboard (0 = off)
VIDEO_POLL_S = max(5.0, _envf("ECHO_VIDEO_POLL_S", 20))
ROTATION_CHECK_S = _envf("ECHO_ROTATION_CHECK_S", 30)   # <= 0 turns the periodic check off
if 0 < ROTATION_CHECK_S < 30:
    ROTATION_CHECK_S = 30.0                            # never more often than once per 30 s
VIDEO_TRACKS = os.environ.get("ECHO_VIDEO_TRACKS", "0").lower() in ("1", "on", "true", "yes")
# the Spotify activity that holds the player (seen 2026-11-23: ...nowplaying.musicinstallation.NowPlayingActivity)
VIDEO_ACT_RE = re.compile(os.environ.get("ECHO_VIDEO_ACT_RE", r"NowPlaying|Video"), re.I)
# the mini player's cover art: resource-id / content-desc patterns for uiautomator, then the
# coordinates checked on the Echo (960x480) as the last resort ("x,y"; empty = no blind tap)
ART_ID_RE = re.compile(os.environ.get("ECHO_VIDEO_ART_ID_RE",
                                      r"now_?playing_?bar.*(?:art|image|cover|thumb)|npb.*(?:art|image|cover)"), re.I)
BAR_ID_RE = re.compile(os.environ.get("ECHO_VIDEO_BAR_ID_RE", r"now_?playing_?bar|npb_?root|mini_?player"), re.I)
ART_XY = os.environ.get("ECHO_VIDEO_ART_XY", "").strip()
LANDSCAPE = (960, 480)
MARK = "@@SPLIT@@"
DISPLAY_SH = "dumpsys window displays | grep -E 'cur=|mCurrentFocus|mCurrentRotation'"
LOCK_SH = "settings put system accelerometer_rotation 0; settings put system user_rotation 0"
# like a tap on the launcher icon: the existing Spotify task comes to the front as it is
RAISE_SH = (f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER "
            f"-f 0x10200000 -n {SPOTIFY_ACT}")
DUMP_SH = ("uiautomator dump /data/local/tmp/spv.xml >/dev/null 2>&1; cat /data/local/tmp/spv.xml 2>/dev/null; "
           "rm -f /data/local/tmp/spv.xml")

_lock = threading.RLock()
VIDEO = {"since": None, "idle_since": None, "how": None}


def _log(msg):
    print(time.strftime("%H:%M:%S") + " " + msg, flush=True)


log = _log          # the listener points this at its own log()


def parse_display(out: str) -> dict:
    """DISPLAY_SH output -> {focus: 'pkg/Activity' | None, size: (w, h) | None, rotation: 0/90/180/270 | None}."""
    f = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([^\s}]+)\}", out or "")
    c = re.search(r"\bcur=(\d+)x(\d+)", out or "")
    r = re.search(r"mCurrentRotation=ROTATION_(\d+)", out or "")
    return {"focus": f.group(1) if f else None,
            "size": (int(c.group(1)), int(c.group(2))) if c else None,
            "rotation": int(r.group(1)) if r else None}


def display() -> dict:
    return parse_display(_sh(DISPLAY_SH))


def _is_wallpanel(d):
    return bool(d.get("focus")) and d["focus"].startswith("xyz.wallpanel.app/")


def _is_spotify(d):
    return bool(d.get("focus")) and d["focus"].startswith(PKG + "/")


def landscape_ok(d) -> bool:
    return d.get("size") == LANDSCAPE and d.get("rotation") in (0, None)


def is_video_player(d) -> bool:
    """Spotify's player activity in front with the display in landscape = the video player (an audio
    episode's Now Playing is the same activity in portrait)."""
    if not _is_spotify(d) or not landscape_ok(d):
        return False
    act = d["focus"].split("/", 1)[1]
    return act not in (".MainActivity", PKG + ".MainActivity") and bool(VIDEO_ACT_RE.search(act))


def _is_portrait_player(d):
    return _is_spotify(d) and d.get("size") == LANDSCAPE[::-1] and \
        bool(VIDEO_ACT_RE.search(d["focus"].split("/", 1)[1]))


def _describe(d):
    sz = "x".join(map(str, d["size"])) if d.get("size") else "?"
    return f"{sz} ROTATION_{d.get('rotation')}"


def rotation_guard(d: dict | None = None, force: bool = False) -> str | None:
    """Lock the kiosk in landscape again when WallPanel has the focus and the display is not 960x480
    ROTATION_0. force=True (right after a return): set the lock whatever the display shows, and
    still only when WallPanel has the focus, so a video shown on purpose is never fought.
    -> what was corrected (for the log), or None."""
    with _lock:
        d = d if d is not None else display()
        if not _is_wallpanel(d):
            return None
        if landscape_ok(d) and not force:
            return None
        before = _describe(d)
        _sh(LOCK_SH)
        if landscape_ok(d):
            return None             # forced lock, nothing was wrong
        after = _wait(lambda: (lambda x: x if landscape_ok(x) else None)(display()), 4.0, step=1.0)
        msg = (f"rotation guard: display was {before} with WallPanel in front; landscape locked again"
               + ("" if after else " (NOT confirmed yet)"))
        log(msg)
        return msg


def item_kind() -> str | None:
    """'episode' / 'track' / 'ad' from the Web API's currently-playing, None when unknown."""
    sh = _api()
    if sh is None:
        return None
    try:
        js = sh._api("GET", "/me/player/currently-playing", {"additional_types": "episode"})
    except Exception:
        return None
    if not js:
        return None
    t = js.get("currently_playing_type") or (js.get("item") or {}).get("type")
    return t if t in ("episode", "track", "ad") else None


def parse_bounds(b: str):
    m = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b or "")
    return tuple(int(x) for x in m.groups()) if m else None


def find_art(xml: str):
    """uiautomator XML of Spotify's main screen -> (x, y) centre of the mini player's cover art, or
    None. Picks a node whose resource-id names the bar's art; else the left square of the bar."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml[xml.find("<"):]) if "<" in (xml or "") else None
    except ET.ParseError:
        return None
    if root is None:
        return None
    nodes = [(n.get("resource-id", "") or "", n.get("content-desc", "") or "", parse_bounds(n.get("bounds")))
             for n in root.iter("node")]
    W, H = LANDSCAPE
    ok = lambda b: b and 0 <= b[0] < b[2] <= W and 0 <= b[1] < b[3] <= H and b[1] >= H // 2
    for rid, _, b in nodes:
        if ART_ID_RE.search(rid) and ok(b) and (b[2] - b[0]) <= 200:
            return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
    bars = [b for rid, _, b in nodes if BAR_ID_RE.search(rid) and ok(b) and (b[2] - b[0]) >= 200]
    if bars:
        b = max(bars, key=lambda b: b[1])                 # the lowest bar
        h = b[3] - b[1]
        return b[0] + h // 2, (b[1] + b[3]) // 2          # the square at its left end = the art
    return None


def _art_xy():
    xy = find_art(_sh(DUMP_SH, timeout=20))
    if xy:
        return xy, "uiautomator"
    m = re.fullmatch(r"(\d{1,3}),\s*(\d{1,3})", ART_XY)
    if m and 0 < int(m.group(1)) < 960 and 240 < int(m.group(2)) < 480:
        return (int(m.group(1)), int(m.group(2))), "ECHO_VIDEO_ART_XY"
    return None, None


def _wait_display(pred, timeout, step=0.8):
    return _wait(lambda: (lambda d: d if pred(d) else None)(display()), timeout, step)


def _home_after(msg_log):
    """Spotify did not give the video: WallPanel back in front, landscape locked."""
    front_wallpanel()
    d = _wait_display(_is_wallpanel, 5.0)
    rotation_guard(d or display(), force=True)
    log(msg_log)


def show_video(before_raise=None) -> tuple[bool, str]:
    """'show the video': Spotify's landscape video player for the current episode, playback untouched.
    -> (shown, sentence). shown False: the sentence is for the voice ('This one is audio only.', ...)
    and WallPanel is in front again. `before_raise` runs just before Spotify comes to the front (the
    listener stops the mic stream there). Raises SpotifyError when the Echo or Spotify fails."""
    with _lock:
        s = session()
        if not s or not s.get("title") or s.get("state") not in (PLAYING, PAUSED, 6):   # 6 = buffering
            return False, "Nothing is playing on Spotify."
        kind = item_kind()
        if kind == "ad":
            return False, "An ad is playing. Ask again in a moment."
        if kind == "track" and not VIDEO_TRACKS:
            return False, "This one is audio only."
        d = display()
        if is_video_player(d):
            _start_video("already")
            return True, "The video is already showing."
        if before_raise:
            before_raise()
        _sh(RAISE_SH)
        d = _wait_display(_is_spotify, 6.0)
        if not d:
            _home_after("video: Spotify did not come to the front")
            raise SpotifyError("Spotify did not come to the front.")
        if is_video_player(d):
            _start_video("raised")
            return True, "Showing the video."
        if _is_portrait_player(d):
            _sh("input keyevent 4")                       # BACK: Now Playing -> main screen; playback goes on
            d = _wait_display(lambda x: _is_spotify(x) and landscape_ok(x) and not _is_portrait_player(x), 5.0)
            if not d:
                _home_after("video: could not leave Spotify's portrait Now Playing")
                raise SpotifyError("Spotify did not open the video.")
        xy, how = _art_xy()
        if not xy:
            _home_after("video: mini player not found (uiautomator) and ECHO_VIDEO_ART_XY not set")
            raise SpotifyError("I could not find Spotify's player bar.")
        log(f"video: tapping the mini player art at {xy[0]},{xy[1]} ({how})")
        _sh(f"input tap {xy[0]} {xy[1]}")
        d = _wait_display(lambda x: is_video_player(x) or _is_portrait_player(x), 7.0)
        if d and is_video_player(d):
            _start_video(how)
            return True, "Showing the video."
        if d and _is_portrait_player(d):
            _sh("input keyevent 4")                       # leave the portrait Now Playing, then home
            _home_after("video: the episode opened in portrait Now Playing = audio only")
            return False, "This one is audio only."
        _home_after(f"video: no player after the tap ({_describe(display())})")
        raise SpotifyError("Spotify did not open the video.")


def _start_video(how):
    VIDEO.update(since=time.monotonic(), idle_since=None, how=how)
    log(f"video: player in front ({how}); auto-return after {VIDEO_IDLE_S:.0f} s paused, cap {VIDEO_CAP_S:.0f} s")


def _stop_video():
    VIDEO.update(since=None, idle_since=None, how=None)


def return_to_dashboard(reason="voice") -> str:
    """WallPanel in front again (REORDER_TO_FRONT: same page), Spotify left as it was (playing or
    paused; never killed: that would drop the Web-API device), then the rotation guard."""
    with _lock:
        _stop_video()
        d = display()
        if _is_wallpanel(d):
            rotation_guard(d, force=True)
            return "The dashboard is already in front."
        s = None
        try:
            s = session()
        except SpotifyError:
            pass
        front_wallpanel()
        d = _wait_display(_is_wallpanel, 6.0)
        if not d:
            front_wallpanel()
            d = _wait_display(_is_wallpanel, 4.0)
        rotation_guard(d or display(), force=True)
        if s and s.get("state") == PLAYING:          # it played before: make sure it still does
            after = session()
            if after and after.get("state") == PAUSED:
                _key("play")
                log("video: Spotify paused when it left the screen; resumed it")
        log(f"video: back to the dashboard ({reason}){'' if d else ' - WallPanel NOT confirmed in front'}")
        return "Back to the dashboard." if d else "The dashboard did not come back."


def watch_tick(now: float | None = None):
    """One step of the background watcher; ONE adb call unless it acts. -> (seconds to the next
    tick, log line or None). While a video is shown (or found in front): back to the dashboard when
    playback has been paused/ended/absent VIDEO_IDLE_S, or paused after VIDEO_CAP_S in all. Otherwise
    the rotation check (only acts with WallPanel in front)."""
    if not _lock.acquire(blocking=False):
        return 5.0, None                   # show_video / a return is running
    try:
        now = time.monotonic() if now is None else now
        if VIDEO["since"] is None:
            if ROTATION_CHECK_S <= 0:
                return 30.0, None
            d = display()
            if is_video_player(d):          # a video opened by hand: the auto-return covers it too
                _start_video("seen")
                return VIDEO_POLL_S, "video: player seen in front; auto-return armed"
            rotation_guard(d)                      # logs a correction itself
            return ROTATION_CHECK_S, None
        out = _sh(DISPLAY_SH + f"; echo {MARK}; dumpsys media_session")
        top, _, ms = out.partition(MARK)
        d, s = parse_display(top), parse_session(ms)
        if _is_wallpanel(d):
            _stop_video()
            rotation_guard(d, force=True)          # logs a correction itself; Spotify may have reset accelerometer_rotation
            return max(ROTATION_CHECK_S, 30.0), "video: dashboard in front again (tap or Home); auto-return off"
        if d["focus"] is None:
            return VIDEO_POLL_S, None      # between windows
        if not _is_spotify(d):
            _stop_video()
            return max(ROTATION_CHECK_S, 30.0), f"video: {d['focus'].split('/')[0]} in front; auto-return off"
        if s and s.get("state") in (PLAYING, 6):
            VIDEO["idle_since"] = None
            return VIDEO_POLL_S, None
        VIDEO["idle_since"] = VIDEO["idle_since"] or now
        idle, total = now - VIDEO["idle_since"], now - VIDEO["since"]
        why = None
        if VIDEO_IDLE_S > 0 and idle >= VIDEO_IDLE_S:
            why = f"not playing for {idle:.0f} s"
        elif VIDEO_CAP_S > 0 and total >= VIDEO_CAP_S:
            why = f"{total / 3600:.1f} h since the video was shown, and not playing"
        if why:
            return_to_dashboard(why)               # logs "video: back to the dashboard (<why>)"
            return max(ROTATION_CHECK_S, 30.0), None
        return VIDEO_POLL_S, None
    finally:
        _lock.release()


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "now"
    try:
        if cmd == "play":
            print(play(" ".join(sys.argv[2:])))
        elif cmd == "followup":
            print(followup(" ".join(sys.argv[2:])))
        elif cmd in ("resume", "pause", "now"):
            print({"resume": resume, "pause": pause, "now": now_playing}[cmd]())
        elif cmd in ("next", "previous"):
            print(globals()[cmd + "_track"]())
        elif cmd == "show":
            print(show_app())
        elif cmd == "video":
            print(show_video()[1])
        elif cmd == "dashboard":
            print(return_to_dashboard("host command"))
        elif cmd == "rotation":
            d = display()
            print(_describe(d), d["focus"], "->", rotation_guard(d) or "no change")
        else:
            print("usage: spotify_echo.py play <query>|followup <text>|resume|pause|next|previous|now|show"
                  "|video|dashboard|rotation")
    except SpotifyError as e:
        print(e)
        sys.exit(1)
