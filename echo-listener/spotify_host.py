"""Voice control of the host's Spotify Connect device (librespot "Echo Show (host)").

Two layers, so most commands work even before the Spotify developer app exists:
  * local  - spotify_stream.py's control port (127.0.0.1:8791): hold/release for the wake word,
             now_playing from librespot's own events. No network, no credentials.
  * Web API - play(query), pause, resume, next, previous via api.spotify.com, aimed at the
             librespot device. Needs the owner's developer app (client id only: Authorization Code
             with PKCE, no client secret) and a one-time sign-in:  python3 spotify_host.py auth

Files (both mode 600, never printed):
  ~/.config/spotify-host/app.env     SPOTIFY_CLIENT_ID=...   (you write it; see docs/install.md)
  ~/.config/spotify-host/token.json  refresh/access token written by `auth`

Public functions (all return a short sentence the listener can speak, or raise SpotifyError):
  play(query_or_uri, raw=None)  -> 'Playing X.' or a clarifying question; raw = whole transcript
  followup(text)                -> answers 'Did you mean A or B?' / corrects 'no, the other one'; None if
                                   the utterance is not a follow-up. pending() says if one is expected.
  resolve(query, raw=None)      -> the decision only (search calls, never plays); spotify_eval.py uses it
  pause(), resume(), next_track(), previous_track(), now_playing()
  hold() / release() / pause_local()  - for media_duck (local only, never raise)
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CONF_DIR = os.path.expanduser(os.environ.get("SPOTIFY_HOST_CONF", "~/.config/spotify-host"))
APP_ENV = os.path.join(CONF_DIR, "app.env")
TOKEN_FILE = os.path.join(CONF_DIR, "token.json")
DEVICE_NAME = os.environ.get("SPH_NAME", "Echo Show (host)")
CTRL = "http://127.0.0.1:" + os.environ.get("SPH_CTRL_PORT", "8791")
REDIRECT = os.environ.get("SPOTIFY_REDIRECT", "http://127.0.0.1:8793/callback")
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"
API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"


class SpotifyError(Exception):
    """Has a speakable message."""


class NoAnswer(SpotifyError):
    """Spotify could not be reached, or did not answer in time: the command may still have arrived."""


# ------------------------------------------------------------------ plumbing (mockable)
import threading as _threading
_conns = {}   # host -> kept-alive HTTPSConnection (saves a TLS handshake, ~0.1 s, per Web API call)
_conn_lock = _threading.Lock()


def _http_keepalive(method, url, body, headers, timeout):
    with _conn_lock:
        return _http_keepalive_locked(method, url, body, headers, timeout)


def _http_keepalive_locked(method, url, body, headers, timeout):
    u = urllib.parse.urlsplit(url)
    key = u.netloc
    path = u.path + ("?" + u.query if u.query else "")
    for attempt in (1, 2):
        c = _conns.get(key)
        if c is None:
            c = _conns[key] = http.client.HTTPSConnection(u.netloc, timeout=timeout)
        try:
            c.timeout = timeout
            c.request(method, path, body=body, headers=headers)
            r = c.getresponse()
            raw = r.read()
            if r.getheader("Connection", "").lower() == "close":
                c.close()
                _conns.pop(key, None)
            try:
                return r.status, (json.loads(raw) if raw else None)
            except ValueError:
                return r.status, None
        except (http.client.HTTPException, OSError):
            c.close()
            _conns.pop(key, None)
            if attempt == 2:
                raise


def _http(method, url, data=None, headers=None, timeout=6.0):
    """-> (status, parsed json or None). Tests replace this function."""
    headers = dict(headers or {})
    body = data                      # bytes (already-encoded JSON) or None
    if isinstance(data, dict):       # a form (token endpoint)
        body = urllib.parse.urlencode(data).encode()
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    if url.startswith("https://"):
        return _http_keepalive(method, url, body, headers, timeout)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, None


def _web(method, url, **kw):
    """_http() to Spotify itself: no network is a SpotifyError like every other failure."""
    try:
        return _http(method, url, **kw)
    except (OSError, http.client.HTTPException) as e:
        raise NoAnswer("Spotify did not answer.") from e


def _local(method, path, timeout=0.8):
    try:
        return _http(method, CTRL + path, data=b"" if method == "POST" else None, timeout=timeout)[1] or {}
    except Exception:
        return {}


# ------------------------------------------------------------------ credentials
def _read_env():
    out = {}
    try:
        with open(APP_ENV) as f:
            for line in f:
                m = re.match(r"\s*([A-Z_]+)\s*=\s*(.*?)\s*$", line)
                if m:
                    out[m.group(1)] = m.group(2).strip("'\"")
    except FileNotFoundError:
        pass
    return out


def client_id():
    cid = os.environ.get("SPOTIFY_CLIENT_ID") or _read_env().get("SPOTIFY_CLIENT_ID")
    if not cid:
        raise SpotifyError("Spotify voice control is not set up yet.")
    return cid


def _save_token(tok):
    os.makedirs(CONF_DIR, mode=0o700, exist_ok=True)
    fd = os.open(TOKEN_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tok, f)
    os.replace(TOKEN_FILE + ".tmp", TOKEN_FILE)


def _load_token():
    try:
        with open(TOKEN_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        raise SpotifyError("Spotify voice control is not signed in yet.")


def access_token():
    tok = _load_token()
    if tok.get("access_token") and tok.get("expires_at", 0) > time.time() + 30:
        return tok["access_token"]
    st, js = _web("POST", ACCOUNTS + "/api/token", data={
        "grant_type": "refresh_token", "refresh_token": tok.get("refresh_token", ""),
        "client_id": client_id()})
    if st != 200 or not js or "access_token" not in js:
        raise SpotifyError("Spotify sign-in expired. Run the Spotify auth step again.")
    tok["access_token"] = js["access_token"]
    tok["expires_at"] = time.time() + int(js.get("expires_in", 3600))
    if js.get("refresh_token"):          # PKCE refresh tokens rotate
        tok["refresh_token"] = js["refresh_token"]
    _save_token(tok)
    return tok["access_token"]


def _api(method, path, params=None, body=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    hdr = {"Authorization": "Bearer " + access_token()}
    data = None
    if method in ("PUT", "POST"):
        data = json.dumps(body).encode() if body is not None else b""
        hdr["Content-Type"] = "application/json"
    st, js = _web(method, url, data=data, headers=hdr)
    if st == 429:
        raise SpotifyError("Spotify is rate limiting us. Try again in a minute.")
    if st == 401:
        raise SpotifyError("Spotify sign-in expired. Run the Spotify auth step again.")
    if st == 403:
        raise SpotifyError("Spotify refused that. Premium and the developer app are needed.")
    if st == 404 and path.startswith("/me/player"):
        raise SpotifyError("The Echo's Spotify player is not running.")
    if st >= 400:
        msg = (js or {}).get("error", {}).get("message", "") if isinstance(js, dict) else ""
        raise SpotifyError(f"Spotify error {st}. {msg}".strip())
    return js


_dev_cache = {}   # DEVICE_NAME -> (id, time); a stale id makes the player call fail and is dropped
DEVICE_TTL = 600.0


def device_id(fresh=False):
    hit = _dev_cache.get(DEVICE_NAME)
    if hit and not fresh and time.time() - hit[1] < DEVICE_TTL:
        return hit[0]
    js = _api("GET", "/me/player/devices") or {}
    for d in js.get("devices", []):
        if d.get("name") == DEVICE_NAME:
            _dev_cache[DEVICE_NAME] = (d["id"], time.time())
            return d["id"]
    _dev_cache.pop(DEVICE_NAME, None)
    raise SpotifyError("The Echo's Spotify player is not online.")


def _player(method, path, body=None):
    """A /me/player call on our device; a cached device id that went stale is refreshed once."""
    try:
        return _api(method, path, {"device_id": device_id()}, body)
    except NoAnswer:
        raise                    # not a stale id, and sent again a "next" could skip two songs
    except SpotifyError:
        if DEVICE_NAME not in _dev_cache:
            raise
        _dev_cache.pop(DEVICE_NAME, None)
        return _api(method, path, {"device_id": device_id(fresh=True)}, body)


# ------------------------------------------------------------------ search: parse -> retrieve -> score -> decide
# What the Web API gives a development-mode app (checked live 2026-11-23): search returns at most 10 items
# per type, no popularity, follower or genre numbers, and no Spotify-owned playlists (editorial lists,
# Discover Weekly, Release Radar, artist radio). So Spotify's own result order is the popularity signal
# (rank), and a playlist is only chosen when a playlist, a genre or a mood was asked for: the playlists
# search finds are made by random users.
import difflib as _difflib
import unicodedata as _ud

SEARCH_LIMIT = 10
ALL_TYPES = "artist,track,album,playlist,show"
TYPE_WORDS = {"playlist": "playlist", "album": "album", "record": "album", "lp": "album",
              "artist": "artist", "band": "artist", "singer": "artist", "group": "artist",
              "song": "track", "track": "track", "tune": "track",
              "podcast": "show", "show": "show"}
_SPOT = r"(?:spotify|spotifi|spotifies|spotty ?fy|spotty ?fi|spot a ?fy|spot ify|potify)"
_CONTRACT_S = {"it", "that", "what", "let", "there", "here", "he", "she", "who", "where", "how"}
_NOT_ARTIST = {"me", "you", "myself", "us", "them", "her", "him", "the way", "now", "your side",
               "yourself", "my side", "the river", "the sea", "night", "day", "the hour", "design"}
GENRES = set("""jazz classical rock pop hip hop rap country blues reggae metal punk folk soul funk disco
edm house techno trance dubstep lofi lo fi ambient rnb r b gospel christmas xmas holiday holidays halloween
50s 60s 70s 80s 90s 2000s 2010s fifties sixties seventies eighties nineties oldies chill chillout chilled
relaxing relaxation relax calm calming sleep sleeping sleepy focus focused focusing study studying
concentration workout gym running run party happy sad romantic love dinner coffee shop cafe rainy rain
morning evening night late piano acoustic instrumental meditation meditating yoga spa indie alternative
grunge latin salsa kpop k bluegrass opera soundtrack soundtracks movie film video game kids children
lullaby lullabies upbeat energetic mellow smooth dance dancing electronic christian worship motown swing
big band bossa nova cumbia reggaeton afrobeats summer winter autumn spring road trip driving cleaning
cooking baby noise white brown nature sounds ocean waves thunderstorm background quiet soft easy listening
throwback throwbacks classic classics hard heavy chillhop romance jams slow fast feel good vibe vibey
cozy wedding sunday saturday friday birthday beach pool bbq barbecue work working writing reading
breakfast lounge bar day days sunny lazy""".split())
_GENRE_GLUE = set("""music songs song beats tunes vibes mix playlist stuff something anything some for to
the a an while with of and n i im me us out get put unwind wake up fall asleep good nice great best new
top hits radio""".split())
PERSONAL = r"(discover weekly|release radar|daily mix(?: \w+)?|on repeat|repeat rewind|time capsule|daylist|day list|blend|wrapped|top songs(?: \d+| of the year| this year)?)"


class Unsupported(SpotifyError):
    """Spotify does not let this app reach it (Discover Weekly and other Spotify-made playlists)."""


def _norm(s):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s.lower()).split())


def _clean(s: str) -> str:
    """Spoken text -> lower case words: accents gone, '&' -> and, possessives and contractions mended
    (also the listener's split form: "quill s", "don t")."""
    s = _ud.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("’", "'").replace("&", " and ").replace("/", " ")
    s = re.sub(r"\b(" + "|".join(_CONTRACT_S) + r")'s\b", r"\1s", s)
    s = re.sub(r"(\w)'s\b", r"\1", s)                       # possessive: quill's -> quill
    s = re.sub(r"'", "", s)                                 # don't -> dont, o' -> o
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    # how Qwen3-ASR spells them (voice-model survey 2026-11-23): "Mister Brightside", "Low-Fi Beats"
    s = re.sub(r"\bmister\b", "mr", s)
    s = re.sub(r"\blow fi\b", "lofi", s)
    w = s.split()
    out = []
    for x in w:                                              # the listener's "quill s" / "don t"
        if out and x == "s":
            if out[-1] in _CONTRACT_S:
                out[-1] += "s"
            continue
        if out and x in ("t", "ll", "re", "ve", "d", "m"):
            out[-1] += x
            continue
        out.append(x)
    return " ".join(out)


def _key(s: str) -> str:
    """Name for comparison: _clean, leading 'the' dropped."""
    t = _clean(s)
    return re.sub(r"^the ", "", t)


def _squash(s: str) -> str:
    """Rough sound-alike key: 'jimmy hendricks' and 'jimi hendrix' -> 'jimihendrix'."""
    s = re.sub(r"\blittle\b", "lil", s)
    s = s.replace(" ", "").replace("ph", "f").replace("ck", "k").replace("cks", "x").replace("ks", "x")
    s = s.replace("z", "s").replace("y", "i").replace("ie", "i").replace("ee", "i").replace("c", "k")
    return re.sub(r"(.)\1+", r"\1", s)


def _core_title(name: str) -> str:
    """'Hey Jude - Remastered 2015' / 'Abbey Road (Remastered 2009)' -> 'hey jude' / 'abbey road'."""
    n = re.sub(r"\s+-\s+.*$", "", name or "")
    n = re.sub(r"[\(\[].*?[\)\]]", " ", n)
    return _key(n) or _key(name)


_SHOW_WRAP = {"show", "podcast", "pod", "the", "official", "radio", "hour", "program", "experience", "with",
              "w", "starring", "presents", "featuring"}


def _show_core(name: str) -> str:
    return " ".join(w for w in _key(name).split() if w not in _SHOW_WRAP)


def _sim(q: str, name: str) -> float:
    """0..1 fuzzy match of two _key()ed strings (stdlib difflib; spacing, doubled letters and word
    order forgiven; a name containing all of the query's words scores by how much of it they cover)."""
    if not q or not name:
        return 0.0
    if q == name:
        return 1.0
    SM = _difflib.SequenceMatcher
    r = SM(None, q, name).ratio()
    r = max(r, SM(None, _squash(q), _squash(name)).ratio())
    tq, tn = q.split(), name.split()
    r = max(r, SM(None, " ".join(sorted(tq)), " ".join(sorted(tn))).ratio())
    if set(tq) <= set(tn):
        cov = len(q.replace(" ", "")) / max(1, len(name.replace(" ", "")))
        r = max(r, 0.62 + 0.33 * cov)
    return min(r, 0.99)


class Request(dict):
    """parse_request() result: text (what to search), kind (artist track album playlist show collection
    personal or None), title/artist/album (for 'X by Y' / 'from the album Z'), latest (episode), mode
    (genre radio by None), variants (other spellings to compare names with)."""
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


def _from_raw(raw: str | None, query: str) -> str:
    """The listener passes its own lower-cased query (digits and apostrophes gone: 'blink', 'quill s').
    When the raw transcript is given and says the same words, take the query from it instead."""
    if not raw:
        return query
    t = (raw or "").replace("’", "'")
    m = None
    for m in re.finditer(r"\b(?:play|put on|listen to|i want to hear|let me hear|can i hear)\b[\s,]*", t, re.I):
        break
    if not m:
        return query
    cand = t[m.end():].strip(" .!?,")
    letters = lambda s: re.sub(r"[^a-z]", "", s.lower().replace("'", ""))
    return cand if letters(cand) == letters(query) else query


def parse_request(q: str) -> Request:
    t = _clean(q)
    t = re.sub(r"^(?:(?:hey |ok |okay )?jarvis )?(?:(?:can|could|would|will) you |please |go ahead and |just )*"
               r"(?:play|put on|listen to|i want to hear|let me hear|can i hear)\b\s*", "", t) if re.match(
        r"^(?:(?:hey |ok |okay )?jarvis )?(?:(?:can|could|would|will) you |please |go ahead and |just )*"
        r"(?:play|put on|listen to|i want to hear|let me hear|can i hear)\b", t) else t
    for _ in range(3):
        t = re.sub(r"\s+(?:please|for me|now|right now|thanks|thank you)$", "", t)
        t = re.sub(r"\s+(?:on|from|in|using|with|via|through|off) (?:the |my )?" + _SPOT + r"(?: app)?$", "", t)
        t = re.sub(r"\s+" + _SPOT + r"$", "", t)
    t = re.sub(r"^(?:me |us )+", "", t).strip()
    R = Request(text=t, kind=None, title=None, artist=None, album=None, latest=False, mode=None, raw=q,
                variants=[])
    if not t:
        return R
    if re.fullmatch(r"(?:some of |all )?(?:my |our )?(?:own )?(?:liked|saved|favorite|favourite|loved|hearted)"
                    r"(?: songs| tracks| music| playlist| songs playlist)?|(?:my |our )(?:favorites|favourites|likes|"
                    r"library|music|songs|collection)|(?:the )?liked songs(?: playlist)?", t):
        R.update(kind="collection", text="liked songs")
        return R
    m = re.fullmatch(r"(?:my |the |our )?" + PERSONAL + r"(?: playlist)?", t)
    if m:
        R.update(kind="personal", text=m.group(1))
        return R
    t = re.sub(r"^(?:some |a little |a bit of |a little bit of |any |my |our )+", "", t)
    # radio / "songs like X": Spotify's radio is not reachable, the seed artist or song is played instead
    m = (re.fullmatch(r"(?:the |a )?(.+?) radio(?: station)?", t)
         or re.fullmatch(r"(?:a |the )?radio(?: station)? (?:for|based on|of|from|like|with) (?:the )?(.+)", t)
         or re.fullmatch(r"(?:more )?(?:songs|music|stuff|something|tracks|artists|anything) (?:like|similar to) (.+)", t))
    if m and not _is_genre(m.group(1)):
        R.update(mode="radio", text=m.group(1))
        return R
    # the latest episode of a show
    m = (re.fullmatch(r"(?:the )?(?:latest|newest|new|last|most recent|recent|todays|this weeks) (?:episode|ep|one|show)s?"
                      r" (?:of|from|on) (.+?)", t)
         or re.fullmatch(r"(?:the )?(?:latest|newest|new|most recent|todays) (.+?) (?:podcast )?(?:episode|ep)", t)
         or re.fullmatch(r"(?:the )?(.+?) (?:latest|newest|new|most recent) (?:podcast )?(?:episode|ep)", t))
    if m:
        R.update(kind="show", latest=True, text=m.group(1))
        R.variants = [m.group(1)]
        m2 = re.fullmatch(r"(.+?) (?:podcast|show)", m.group(1))
        if m2:
            R.text = m2.group(1)
        return R
    # "anything by X", "songs by X", "music from X"
    m = re.fullmatch(r"(?:anything|something|songs|some songs|music|tracks|stuff|hits|tunes|the hits|greatest hits|"
                     r"the greatest hits|the best|top songs|top hits|popular songs|the music|the songs)"
                     r" (?:by|from|of) (?:the band |the artist |the singer )?(.+)", t)
    if m:
        R.update(kind="artist", mode="by", text=m.group(1))
        return R
    if _is_genre(t):
        R.update(kind="playlist", mode="genre", text=_genre_text(t))
        return R
    full = t
    # type words: "the album X", "X podcast", "the song X"
    m = re.fullmatch(r"(?:the |a |that )?(playlist|album|record|lp|artist|band|singer|group|song|track|tune|"
                     r"podcast|show)(?: called| named| titled)? (.+)", t)
    if m and not re.fullmatch(r"\d+(?: by .+)?", m.group(2)):
        R.kind, t = TYPE_WORDS[m.group(1)], m.group(2)
    else:
        m = re.fullmatch(r"(.+?) (playlist|album|record|lp|song|track|podcast|show|band)(?: episodes?)?", t)
        if m:
            R.kind, t = TYPE_WORDS[m.group(2)], m.group(1)
            if m.group(2) in ("show", "podcast"):
                R.variants.append(full)
        else:
            m = re.fullmatch(r"(.+?) (songs|music|tracks|hits)", t)
            if m:
                R.update(kind="artist", mode="by")
                t = m.group(1)
    t = re.sub(r"^(?:the |a )(?=(?:playlist|album|song|podcast|show) )", "", t)
    # "X from the album Y"
    m = re.fullmatch(r"(.+?) (?:from|off|off of|on) the (?:album|record) (.+)", t)
    if m:
        R.update(title=m.group(1), album=m.group(2))
        if not R.kind:
            R.kind = "track"
        t = m.group(1)
    # "X by Y" (last 'by'; 'stand by me' is not split)
    m = re.fullmatch(r"(.+) by (?:the band |the artist |the singer )?(.+)", t)
    if m and m.group(2) not in _NOT_ARTIST and R.kind not in ("artist", "show", "playlist"):
        R.update(title=m.group(1), artist=m.group(2))
    R.text = t
    if full != t and full not in R.variants and R.kind != "show":
        R.variants.append(full)
    if R.kind == "show" and re.search(r"\w{4,}s$", t):   # 'marla quills podcast': possessive, no apostrophe
        R.variants.append(t[:-1])
    return R


def _is_genre(t: str) -> bool:
    w = t.split()
    return bool(w) and all(x in GENRES or x in _GENRE_GLUE for x in w) and any(x in GENRES for x in w)


def _genre_text(t: str) -> str:
    w = [x for x in t.split() if x not in _GENRE_GLUE or x in GENRES]
    return " ".join(w) or t


def parse_query(q: str):
    """Old interface (kept for callers): -> (text, kind)."""
    r = parse_request(q)
    kind = r.kind if r.kind in ("artist", "track", "album", "playlist", "show") and r.mode != "by" else None
    if r.mode == "genre":
        kind = "playlist" if re.search(r"\bplaylist\b", q.lower()) else None
    text = r.text if not r.artist else f"{r.title} by {r.artist}"
    return re.sub(r"^the ", "", text), kind


# ------------------------------------------------------------------ candidates
_BAD_ARTIST = re.compile(r"karaoke|tribute|made famous|originally performed|cover band|the hit crew|"
                         r"lullaby|piano tribute|in the style of|soundalike|backing track", re.I)
_VERSION = re.compile(r"\b(live|remix|karaoke|instrumental|cover|acoustic|sped up|slowed|reverb|8d|tribute|"
                      r"demo|re-recorded|mixed|mix|version|edit|parody)\b", re.I)
RANK_BONUS = [0.12, 0.08, 0.06, 0.045, 0.035, 0.03, 0.025, 0.02, 0.015, 0.01]
TYPE_PRIOR = {"artist": 0.05, "track": 0.04, "album": 0.02, "show": 0.0, "playlist": -0.12}


def _search_plan(R: Request):
    """-> [(q, types)] search calls (the API does all types of one call in one round trip)."""
    k, t = R.kind, R.text
    if k == "collection" or k == "personal":
        return []
    if R.mode == "genre":
        return [(t, "playlist")]
    if R.mode == "radio":
        return [(t, "artist,track")]
    if k in ("track", "album") and (R.artist or R.album):
        flt = f"{'track' if k == 'track' else 'album'}:{R.title}"
        flt += f" artist:{R.artist}" if R.artist else ""
        flt += f" album:{R.album}" if R.album and k == "track" else ""
        return [(flt, k), (f"{R.title} {R.artist or R.album}", k + (",album" if k == "track" and R.album else ""))]
    if k:
        return [(t, k)]
    if R.artist:
        return [(f"track:{R.title} artist:{R.artist}", "track"),
                (f"{R.title} {R.artist}", "track,album,artist,show")]
    return [(t, ALL_TYPES)]


def _candidates(results_list):
    """[(call_index, /search json)] -> [candidate dict], de-duplicated by uri (best rank kept)."""
    out = {}
    for ci, res in results_list:
        for tp in ("artist", "track", "album", "playlist", "show"):
            items = [i for i in ((res or {}).get(tp + "s") or {}).get("items") or [] if i and i.get("uri")]
            for rank, it in enumerate(items):
                c = out.get(it["uri"])
                if c and c["rank"] <= rank:
                    continue
                owner = (it.get("owner") or {})
                out[it["uri"]] = {
                    "type": tp, "uri": it["uri"], "name": it.get("name") or "", "rank": rank, "call": ci,
                    "artists": [a.get("name", "") for a in it.get("artists") or []],
                    "album": (it.get("album") or {}).get("name", "") if tp == "track" else "",
                    "album_type": it.get("album_type", ""),
                    "owner": owner.get("id", ""), "owner_name": owner.get("display_name", ""),
                    "show_core": _show_core(it.get("name", "")) if tp == "show" else "",
                    "episodes": it.get("total_episodes") or 0}
    return list(out.values())


def _qvariants(R):
    v = [_key(R.text)] + [_key(x) for x in R.variants or []]
    return [x for i, x in enumerate(v) if x and x not in v[:i]]


def _score(c, R, cands):
    """One candidate's score (higher is better) and its plain name similarity."""
    qs = _qvariants(R)
    tp = c["type"]
    if tp in ("track", "album"):
        core = _core_title(c["name"])
        a0 = _key(c["artists"][0]) if c["artists"] else ""
        if R.artist or R.album:
            ts = max(_sim(_key(R.title), core), max((_sim(q, core) for q in qs), default=0))
            if R.artist:
                as_ = max((_sim(_key(R.artist), _key(a)) for a in c["artists"]), default=0)
                base = 0.55 * ts + 0.45 * as_
            else:
                base = 0.6 * ts + 0.4 * _sim(_key(R.album), _core_title(c["album"])) if tp == "track" else ts
        else:
            base = max(max(_sim(q, core) for q in qs),
                       max((_sim(q, core + " " + a0) for q in qs), default=0) - 0.02,
                       max((_sim(q, a0 + " " + core) for q in qs), default=0) - 0.02)
        if _VERSION.search(c["name"]) and not any(_VERSION.search(q) for q in qs):
            base -= 0.04
        if any(_BAD_ARTIST.search(a) for a in c["artists"]):
            base -= 0.15
    elif tp == "show":
        head = _key(re.split(r"\s+(?:with|w/|feat\.?|featuring|hosted by|by)\s+|\s*[:|]\s+|\s+-\s+", c["name"])[0])
        base = max(max(_sim(q, _key(c["name"])) for q in qs), max(_sim(q, head) for q in qs),
                   max(_sim(" ".join(w for w in q.split() if w not in _SHOW_WRAP), c["show_core"]) for q in qs))
    else:
        base = max(_sim(q, _key(c["name"])) for q in qs)
    if tp == "artist" and _BAD_ARTIST.search(c["name"]):
        base -= 0.15
    s = base + RANK_BONUS[min(c["rank"], len(RANK_BONUS) - 1)]
    if not R.kind and R.mode is None:
        s += TYPE_PRIOR.get(tp, 0)
    if R.mode == "radio" and tp == "artist":
        s += 0.03
    if base >= 0.999 and not any(   # exact name, unless Spotify ranks a sound-alike above it
            x["type"] == tp and x["rank"] < c["rank"] and _squash(_key(x["name"])) == _squash(_key(c["name"]))
            and _key(x["name"]) != _key(c["name"]) for x in cands):
        s += 0.08
    # No popularity numbers: what else the results say about this candidate stands in for it.
    top_tracks = [x for x in cands if x["type"] == "track" and x["rank"] < 5]
    if tp == "artist":       # the top tracks and albums are this artist's ('led zep lin' -> Led Zeppelin);
        me = _key(c["name"])  # tracks titled like the query say nothing about an artist of that name
        by_me = lambda x: any(a == me or re.search(r"\b" + re.escape(me) + r"\b", a) for a in map(_key, x["artists"]))
        n = sum(1 for x in top_tracks if by_me(x) and max(_sim(q, _core_title(x["name"])) for q in qs) < 0.8)
        n += sum(1 for x in cands if x["type"] == "album" and x["rank"] < 5 and by_me(x)
                 and max(_sim(q, _core_title(x["name"])) for q in qs) < 0.8)
        s += 0.03 * min(n, 5) - (0.05 if n == 0 else 0)
    elif tp == "track" and not R.artist:   # a song many top tracks share the title of (covers): the famous one
        same = [x for x in top_tracks if _core_title(x["name"]) == _core_title(c["name"])]
        s += 0.03 * (len(same) - 1)
    elif tp == "album":      # other top tracks from this album
        n = sum(1 for x in top_tracks if _core_title(x["album"]) == _core_title(c["name"])
                and _core_title(x["name"]) != _core_title(c["name"])
                and set(map(_key, x["artists"])) & set(map(_key, c["artists"])))
        s += 0.03 * min(n, 4)
    elif tp == "show" and not R.kind:      # Spotify's first show, and a real running one (many episodes)
        e = c.get("episodes") or 0
        if c["rank"] <= 1:
            s += 0.10 if e >= 150 else 0.05 if e >= 50 else 0.0 if e >= 10 else -0.06
            hit = next((x for x in top_tracks if x["rank"] == 0), None)
            covers = sum(1 for x in top_tracks if hit and _core_title(x["name"]) == _core_title(hit["name"]))
            if c["rank"] == 0 and e >= 150 and base >= 0.999 and covers < 3:
                s += 0.06          # a song named after a big show is a novelty (not when it is everywhere: 'Hey Ya')
        elif e < 10:
            s -= 0.06
    return s, base


def _same_thing(a, b) -> bool:
    """Two candidates a listener would not tell apart (same song by the same artist, a remaster...)."""
    if a["type"] != b["type"] and {a["type"], b["type"]} != {"track", "album"}:
        return False
    if a["type"] in ("track", "album") or b["type"] in ("track", "album"):
        return (_core_title(a["name"]) == _core_title(b["name"])
                and bool(set(map(_key, a["artists"])) & set(map(_key, b["artists"]))))
    if a["type"] == "show":
        return a["show_core"] == b["show_core"]
    return _key(a["name"]) == _key(b["name"])


def label(c) -> str:
    tp = c["type"]
    if tp == "track":
        by = ", ".join(c["artists"][:2])
        return f"{c['name']} by {by}" if by else c["name"]
    if tp == "album":
        by = c["artists"][0] if c["artists"] else ""
        return f"the album {c['name']}" + (f" by {by}" if by else "")
    if tp == "playlist":
        return f"the playlist {c['name']}"
    if tp == "collection":
        return "your Liked Songs"
    return c["name"]


def _label(i, kind):
    """Label for a raw API item (now_playing)."""
    if kind == "track":
        by = ", ".join(a["name"] for a in i.get("artists", [])[:2])
        return f"{i['name']} by {by}" if by else i["name"]
    return f"the {kind} {i['name']}" if kind in ("playlist", "album") else i["name"]


def _ask_label(c) -> str:
    tp = c["type"]
    if tp == "artist":
        return f"the artist {c['name']}"
    if tp == "show":
        return f"the podcast {c['name']}"
    if tp == "track":
        return "the song " + label(c)
    return label(c)


def _spoken(s: str) -> str:
    """'Hey Jude - Remastered 2015 by The Beatles' -> 'Hey Jude by The Beatles'; drops '(feat. ...)' and
    the like for the voice."""
    s = re.sub(r"\s+-\s+.*?(?= by |$)", "", s)
    s = re.sub(r"\s*[\(\[](?:feat|ft|with|remaster|remastered|deluxe|expanded|anniversary|\d{4} remaster)[^\)\]]*[\)\]]",
               "", s, flags=re.I)
    return s


# decision thresholds (tuned on the spoken eval set, see spotify_eval.py)
ASK_MARGIN = 0.04     # top two different things this close -> ask
ASK_MIN = 0.80        # ... when the runner-up also matches at least this well
LOW_MATCH = 0.55      # best name match below this -> "Did you mean X?"


def decide(R: Request, results_list) -> dict:
    """-> {action: play|ask|none, choice, options, alts, reply}. No network."""
    cands = _candidates(results_list)
    if R.mode == "genre":       # any matching playlist will do; Spotify's order is the popularity
        cands = [c for c in cands if c["type"] == "playlist"]
    elif R.kind in ("artist", "track", "album", "show", "playlist"):
        allowed = {R.kind} | ({"album"} if R.kind == "track" and R.album else set())
        cands = [c for c in cands if c["type"] in allowed] or cands
    if R.mode == "radio":
        cands = [c for c in cands if c["type"] in ("artist", "track")] or cands
    for c in cands:
        c["score"], c["sim"] = _score(c, R, cands)
    cands.sort(key=lambda c: -c["score"])
    if not cands:
        return {"action": "none", "choice": None, "options": [], "alts": [], "reply": None}
    top = cands[0]
    if top["type"] == "album" and R.kind != "album":   # a single: the song, not its one-song album
        twin = next((c for c in cands[1:6] if c["type"] == "track" and _same_thing(c, top)), None)
        if twin:
            cands.remove(twin)
            cands.insert(0, twin)
            top = twin
    alts = [top]
    for c in cands[1:]:
        if not any(_same_thing(c, a) for a in alts):
            alts.append(c)
    d = {"action": "play", "choice": top, "options": [], "alts": alts[:6], "request": R}
    if R.mode == "genre":
        return d
    if top["sim"] < LOW_MATCH:
        d.update(action="ask", options=[top])
        return d
    if len(alts) > 1:
        r = alts[1]
        close = r["score"] >= top["score"] - ASK_MARGIN and r["sim"] >= ASK_MIN
        same_name_same_type = r["type"] == top["type"] and (
            _core_title(r["name"]) == _core_title(top["name"]) if r["type"] in ("track", "album")
            else _key(r["name"]) == _key(top["name"]))
        if close and not same_name_same_type and not (R.kind and r["type"] == top["type"] and r["rank"] > top["rank"]
                                                       and _sim(_key(r["name"]), _key(top["name"])) > 0.85):
            d.update(action="ask", options=[top, r])
    return d


def question(d) -> str:
    o = d["options"]
    if len(o) == 1:
        return f"I'm not sure I got that. Did you mean {_spoken(_ask_label(o[0]))}?"
    a, b = (_spoken(_ask_label(x)) for x in o[:2])
    if o[0]["type"] == o[1]["type"]:
        a, b = _spoken(label(o[0])), _spoken(label(o[1]))
    return f"Did you mean {a}, or {b}?"


def resolve(query: str, raw: str | None = None) -> dict:
    """Spoken query -> decision (search calls only, never plays)."""
    R = parse_request(_from_raw(raw, query))
    if R.kind == "collection":
        return {"action": "play", "choice": {"type": "collection", "uri": None, "name": "Liked Songs",
                                             "artists": [], "rank": 0}, "options": [], "alts": [], "request": R}
    if R.kind == "personal":
        raise Unsupported(f"Spotify doesn't let me open {R.text.title()} directly.")
    if not R.text:
        return {"action": "none", "choice": None, "options": [], "alts": [], "request": R}
    results = [(i, _api("GET", "/search", {"q": q, "type": tp, "limit": SEARCH_LIMIT}) or {})
               for i, (q, tp) in enumerate(_search_plan(R))]
    d = decide(R, results)
    d["request"] = R
    return d


def pick(results: dict, text: str, kind: str | None):
    """Old interface (kept for callers): choose (uri, label, is_context) from one /search response."""
    R = parse_request(text)
    if kind:
        R.kind = kind
        R.mode = None
    d = decide(R, [(0, results)])
    c = d["choice"]
    if not c:
        return None
    return c["uri"], label(c), c["type"] != "track"


# ------------------------------------------------------------------ follow-ups ("no, the other one")
FOLLOWUP_S = float(os.environ.get("SPOTIFY_FOLLOWUP_S", "60"))
_fstate = {"last": None, "pending": None}   # last: {d, idx, t}; pending: {d, t}
_flock = _threading.Lock()

_YES = r"(?:yes|yeah|yep|yup|sure|ok|okay|correct|right|that one|that s it|thats it|thats right|please|do it|play it|go ahead)"
_NO = r"(?:no|nope|nah|wrong|not that(?: one)?|not this(?: one)?|that s wrong|thats wrong|that s not it|thats not it|" \
      r"wrong one|wrong song|wrong thing|wrong podcast|wrong show|wrong artist|not what i (?:asked for|said|meant|wanted)|" \
      r"try again)"
_OTHER = r"(?:the )?(?:other|second|next|another|different|2nd)(?: one)?|the latter|neither"
_TYPE_SAY = {"podcast": "show", "show": "show", "song": "track", "track": "track", "artist": "artist",
             "band": "artist", "singer": "artist", "music": "artist", "album": "album", "playlist": "playlist",
             "episode": "show"}


def _pick_by_words(rest, options):
    """'the podcast' / 'the second one' / 'the Marla Quill Show' -> index into options, or None."""
    if not rest:
        return None
    if re.fullmatch(r"(?:the )?(?:first|1st|former|top)(?: one)?", rest):
        return 0
    if re.fullmatch(r"(?:the )?(?:second|other|2nd|latter|next)(?: one)?", rest):
        return 1 if len(options) > 1 else None
    m = re.fullmatch(r"(?:the |a |that )?(podcast|show|song|track|artist|band|singer|music|album|playlist|episode)s?(?: one)?", rest)
    if m:
        want = _TYPE_SAY[m.group(1)]
        for i, o in enumerate(options):
            if o["type"] == want:
                return i
        return None
    best, bi = 0.0, None
    for i, o in enumerate(options):
        s = max(_sim(_key(rest), _key(o["name"])), _sim(_key(rest), _show_core(o["name"])) if o["type"] == "show" else 0)
        if s > best:
            best, bi = s, i
    return bi if best >= 0.75 else None


def followup(text: str):
    """Call with every utterance BEFORE normal routing. -> a spoken reply when it answered a pending
    question ('the podcast', 'yes') or corrected the last pick ('no, the other one'), else None
    (nothing consumed; the listener routes the utterance as usual). Only acts within FOLLOWUP_S seconds
    of a pick or a question."""
    with _flock:
        now = time.time()
        pend = _fstate["pending"] if _fstate["pending"] and now - _fstate["pending"]["t"] < FOLLOWUP_S else None
        last = _fstate["last"] if _fstate["last"] and now - _fstate["last"]["t"] < FOLLOWUP_S else None
    if not pend and not last:
        return None
    t = _clean(text)
    t = re.sub(r"^(?:(?:hey |ok |okay )?jarvis )", "", t).strip()
    t = re.sub(r"\s+(?:please|thanks|thank you)$", "", t)
    if not t:
        return None
    if pend:
        opts = pend["d"]["options"]
        if re.fullmatch(r"(?:no|nope|neither|neither of them|none|cancel|never mind|nevermind|forget it|stop)", t):
            with _flock:
                _fstate["pending"] = None
            return "Okay."
        if re.fullmatch(_YES + r"(?: (?:please|thanks))?", t) and len(opts) >= 1:
            return _play_choice(pend["d"], opts[0])
        rest = re.sub(r"^(?:" + _YES + r"|i meant|i mean|i said|i want|play|the one)\s+", "", t)
        rest = re.sub(r"^(?:i meant|i mean|play)\s+", "", rest)
        i = _pick_by_words(rest, opts)
        if i is not None:
            return _play_choice(pend["d"], opts[i])
        m = re.fullmatch(r"(?:no|nope)\s+(?:i meant |i mean |i said |play )?(.+)", t)
        if m and len(opts) == 1:
            return play(m.group(1))
        return None
    # correcting the last pick
    m = re.fullmatch(r"(?:" + _NO + r")(?:\s+(?:i meant|i mean|i said|i wanted|i want|play|it s|its|give me|put on))?"
                     r"(?:\s+(.*))?", t) or re.fullmatch(r"(" + _OTHER + r")", t)
    if not m:
        m2 = re.fullmatch(r"(?:i meant|i said|i wanted) (.+)", t)
        if not m2:
            return None
        rest = m2.group(1)
    else:
        rest = (m.group(1) or "").strip() if m.lastindex else ""
        if re.fullmatch(_OTHER, t):
            rest = "the other one"
    rest = re.sub(r"^(?:no|not that|but)\s+", "", rest)
    d, idx = last["d"], last["idx"]
    alts = d.get("alts") or []
    remaining = [a for i, a in enumerate(alts) if i != idx and i not in last.get("tried", ())]
    if not rest or re.fullmatch(r"(?:the |a )?(?:other|next|second|different|another|right|correct)(?: one)?|"
                                r"something else|the latter|neither", rest):
        if not remaining:
            with _flock:
                _fstate["last"] = None
            return "Sorry, that was the only good match I found. Try saying it another way."
        return _play_choice(d, remaining[0], tried=last)
    i = _pick_by_words(rest, remaining)
    if i is not None:
        return _play_choice(d, remaining[i], tried=last)
    if re.fullmatch(r"(?:the |a )?(podcast|show|song|track|artist|band|singer|music|album|playlist|episode)s?", rest):
        return f"Sorry, I didn't find a {rest.split()[-1]} for that."
    return play(rest)                          # "no, I meant Hotel California by the Eagles"


def _play_choice(d, c, tried=None) -> str:
    alts = d.get("alts") or []
    idx = next((i for i, a in enumerate(alts) if a["uri"] == c["uri"]), -1)
    done = set(tried.get("tried", ())) | {tried["idx"]} if tried else set()
    reply = _start(c, d.get("request"))
    with _flock:
        _fstate["pending"] = None
        _fstate["last"] = {"d": d, "idx": idx, "t": time.time(), "tried": done}
    return reply


def _start(c, R=None) -> str:
    """Start playback of a chosen candidate on our device -> 'Playing X.'"""
    tp = c["type"]
    if tp == "collection":
        me = _api("GET", "/me") or {}
        if not me.get("id"):
            raise SpotifyError("I couldn't open your Liked Songs.")
        _player("PUT", "/me/player/play", {"context_uri": f"spotify:user:{me['id']}:collection"})
        return "Playing your Liked Songs."
    if tp == "show":
        eps = _api("GET", f"/shows/{c['uri'].rsplit(':', 1)[1]}/episodes", {"limit": 1, "market": "from_token"}) or {}
        ep = next((e for e in eps.get("items") or [] if e and e.get("uri")), None)
        if not ep:
            raise SpotifyError(f"I couldn't find an episode of {c['name']}.")
        _player("PUT", "/me/player/play", {"uris": [ep["uri"]]})
        return f"Playing the latest {c['name']}." if (R and R.latest) else f"Playing {c['name']}, the latest episode."
    body = {"uris": [c["uri"]]} if tp == "track" else {"context_uri": c["uri"]}
    _player("PUT", "/me/player/play", body)
    return f"Playing {_spoken(label(c))}."


def pending() -> str | None:
    """'question' while a clarification waits for an answer, 'correctable' just after a pick, else None.
    (A listener could keep the mic open without the wake word while this is set.)"""
    now = time.time()
    if _fstate["pending"] and now - _fstate["pending"]["t"] < FOLLOWUP_S:
        return "question"
    if _fstate["last"] and now - _fstate["last"]["t"] < FOLLOWUP_S:
        return "correctable"
    return None


# ------------------------------------------------------------------ public API
def play(query: str | None = None, raw: str | None = None) -> str:
    """Play a spotify: URI or a spoken query on our player; no query = resume. `raw` is the full
    transcript ('Play Marla Quill's podcast on Spotify.'), used for digits and apostrophes the
    listener's own query lost. Returns what to SAY: 'Playing X.' or a short question."""
    if not query or not query.strip():
        return resume()
    device_id()                      # "not online" before searching (cached: no extra call)
    q = query.strip()
    if q.startswith("spotify:"):
        body = {"uris": [q]} if q.startswith("spotify:track:") else {"context_uri": q}
        _player("PUT", "/me/player/play", body)
        return "Playing that."
    d = resolve(q, raw)
    if d["action"] == "none":
        text = d["request"].text if d.get("request") else q
        raise SpotifyError(f"I couldn't find {text} on Spotify." if text else "What should I play?")
    if d["action"] == "ask":
        with _flock:
            _fstate["pending"] = {"d": d, "t": time.time()}
            _fstate["last"] = None
        return question(d)
    return _play_choice(d, d["choice"])


def pause() -> str:
    _api("PUT", "/me/player/pause", {"device_id": device_id()})
    return "Paused."


def resume() -> str:
    _api("PUT", "/me/player/play", {"device_id": device_id()})
    return "Resuming."


def next_track() -> str:
    _api("POST", "/me/player/next", {"device_id": device_id()})
    return "Next song."


def previous_track() -> str:
    _api("POST", "/me/player/previous", {"device_id": device_id()})
    return "Going back."


def now_playing() -> str:
    """Local first (librespot's events, no credentials needed), Web API as a fallback."""
    st = _local("GET", "/state")
    t = st.get("track") or {}
    if t.get("name"):
        artists = (t.get("artists") or "").replace("\n", ", ")
        what = f"{t['name']} by {artists}" if artists else t["name"]
        return ("Playing " if st.get("playing") else "Paused on ") + what + "."
    try:
        js = _api("GET", "/me/player/currently-playing")
    except NoAnswer:
        raise
    except SpotifyError:
        return "Nothing is playing."
    if not js or not js.get("item"):
        return "Nothing is playing."
    return ("Playing " if js.get("is_playing") else "Paused on ") + _label(js["item"], "track") + "."


def hold():
    """Wake word: stop the Echo's stream now and stall librespot.
    -> True/False (was music playing), or None when spotify-host is not running."""
    r = _local("POST", "/hold")
    return bool(r["was_playing"]) if "was_playing" in r else None


def host_playing() -> bool:
    return bool(_local("GET", "/state").get("playing"))


def release() -> None:
    _local("POST", "/release")


def pause_local() -> None:
    _local("POST", "/pause_local")


def warm() -> None:
    """Refresh the token if needed, cache the device id and open the API connection (~0.15 s).
    The listener calls it in the background at the wake word, so a music command finds them ready."""
    try:
        access_token()
        device_id()
    except Exception:
        pass


def configured() -> bool:
    try:
        client_id()
        _load_token()
        return True
    except SpotifyError:
        return False


# ------------------------------------------------------------------ one-time sign-in (PKCE)
def auth(open_browser=True):
    """Prints a URL; the owner opens it on the host, signs in on Spotify's own page, clicks Agree."""
    import http.server
    import threading
    cid = client_id()
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = ACCOUNTS + "/authorize?" + urllib.parse.urlencode({
        "client_id": cid, "response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPES,
        "code_challenge_method": "S256", "code_challenge": challenge, "state": state})
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("state", [""])[0] == state:
                got.update({k: v[0] for k, v in qs.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab." if "code" in got else b"Sign-in failed.")

    p = urllib.parse.urlparse(REDIRECT)
    srv = http.server.HTTPServer((p.hostname, p.port), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    print("Open this link in the browser on this computer:\n\n" + url + "\n", flush=True)
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    t0 = time.time()
    while "code" not in got and "error" not in got and time.time() - t0 < 300:
        time.sleep(0.3)
    srv.server_close()
    if "code" not in got:
        raise SystemExit(f"No sign-in received ({got.get('error', 'timeout')}).")
    st, js = _http("POST", ACCOUNTS + "/api/token", {
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": REDIRECT,
        "client_id": cid, "code_verifier": verifier})
    if st != 200 or not js or "refresh_token" not in js:
        raise SystemExit(f"Token exchange failed (HTTP {st}).")
    _save_token({"refresh_token": js["refresh_token"], "access_token": js["access_token"],
                 "expires_at": time.time() + int(js.get("expires_in", 3600))})
    print(f"Signed in. Token saved to {TOKEN_FILE} (mode 600).")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    try:
        if cmd == "auth":
            auth()
        elif cmd == "status":
            print("configured" if configured() else "not configured", "|", now_playing())
        elif cmd == "devices":
            print([d.get("name") for d in (_api("GET", "/me/player/devices") or {}).get("devices", [])])
        elif cmd == "play":
            print(play(" ".join(sys.argv[2:])))
        elif cmd in ("pause", "resume", "now_playing"):
            print(globals()[cmd]())
        elif cmd in ("next", "previous"):
            print(globals()[cmd + "_track"]())
        else:
            print("usage: spotify_host.py auth|status|devices|play <query>|pause|resume|next|previous")
    except SpotifyError as e:
        print(e)
        sys.exit(1)
