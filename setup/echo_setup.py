#!/usr/bin/env python3
"""Set up the Echo assistant on this computer. Standard library only; never needs root. Python 3.11 or newer.

  echo_setup.py init                 write settings.toml and secrets.env to fill in
  echo_setup.py check [--quiet]      are the settings complete and right?
  echo_setup.py venvs                Python packages, pinned with checksums (uses uv)
  echo_setup.py models               download the speech and voice models and check them
  echo_setup.py model                find, test and set up a local model that suits this computer (--show: only look)
  echo_setup.py install [--dry-run] [--start] [--replace]
                                     write the configuration, pages and services; --start also starts them
  echo_setup.py doctor               is everything running?
  echo_setup.py update [--check] [--to VERSION]
                                     get the newest release and bring everything to it (--check: only look)
  echo_setup.py find-echo            follow the Echo to a new address (a timer runs this)
  echo_setup.py uninstall [--dry-run]    take away what install wrote; settings, models, notes and Home Assistant's data stay

install can be run again any time: it writes only what changed, never touches a file it did not write unless --replace is given (the old one is
kept as FILE.before-echo-assistant), and stops before writing anything when the settings are wrong."""
from __future__ import annotations

import sys
if sys.version_info < (3, 11):
    raise SystemExit("echo_setup: Python 3.11 or newer is needed; this one is " + sys.version.split()[0])

import argparse
import base64
import contextlib
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import tomllib
import urllib.request
import zoneinfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))         # the services run this file with -I, which leaves its own folder out
import downloads  # noqa: E402
import local_model  # noqa: E402
import prerequisites  # noqa: E402
import probes  # noqa: E402
import readiness  # noqa: E402
import updates  # noqa: E402
from downloads import file_digest  # noqa: E402

CONF = Path(os.environ.get("ECHO_ASSISTANT_CONF") or "~/.config/echo-assistant").expanduser()
UNITS = Path(os.environ.get("ECHO_ASSISTANT_UNITS") or "~/.config/systemd/user").expanduser()
TEMPLATES = ROOT / "setup" / "templates"
TOPIC = "wallpanel/mywallpanel"
WHISPER = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
PAGES = ("dashboard.html", "claude-dashboard.html", "cooking.html", "art.html", "agenda.html", "voice-overlay.js")


DOCTOR_S = 300              # how long an update waits until everything answers; a local model reads its instructions first
PYTHON = "3.14"             # the one the locks in setup/requirements are made for


class Problem(Exception):
    """Something to tell the user, without a traceback."""


class Busy(Problem):
    """Another copy of this program is at work."""


# ------------------------------------------------------------------ settings
MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")
ENTITY = re.compile(r"[a-z_]+\.[a-z0-9_]+")
SAFE = re.compile(r"[^\x00-\x1f\x7f\"'`$\\]*")      # echo.env is read by systemd and by bash


def _text(v):
    return None if isinstance(v, str) and SAFE.fullmatch(v) else "must be text without quotes, $, \\ or `"


def _label(v):
    return None if isinstance(v, str) and re.fullmatch(r"[^\x00-\x1f\x7f\"`$\\]*", v) else "must be text without double quotes, $, \\ or `"


def _maybe(check):
    return lambda v: None if v == "" else check(v)


def _ip(v):
    try:
        a = ipaddress.IPv4Address(v if isinstance(v, str) else "")
    except ValueError:
        return "must be an address such as 10.0.0.5"
    return "must be an address on your own network" if a.is_loopback or a.is_multicast or a.is_unspecified or a.is_global else None


def _mac(v):
    return None if isinstance(v, str) and MAC.fullmatch(v.lower()) else "must look like aa:bb:cc:dd:ee:ff"


def _entity(*kinds):
    def f(v):
        return None if isinstance(v, str) and ENTITY.fullmatch(v) and v.split(".")[0] in kinds else f"must be an entity such as {kinds[0]}.name"
    return f


def _name(v):
    return None if isinstance(v, str) and re.fullmatch(r"[a-z0-9_]+", v) else "must be small letters, digits and _ only"


def _num(lo, hi):
    return lambda v: None if type(v) is int and lo <= v <= hi else f"must be a whole number from {lo} to {hi}"


def _flag(v):
    return None if type(v) is bool else "must be true or false"


def _path(v):
    return _text(v) or (None if v.startswith(("/", "~/")) and " " not in v else "must be a full path without spaces, or start with ~/")


def _url(scheme):
    return lambda v: None if isinstance(v, str) and re.fullmatch(scheme + r"://[A-Za-z0-9.:_/-]+", v) else f"must be an address starting with {scheme}://"


def _zone(v):
    try:
        zoneinfo.ZoneInfo(v)
        return None
    except (TypeError, ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
        return "is not a time zone; it must look like Europe/Berlin"


def _climate(v):
    if not isinstance(v, list) or len(v) > 2:
        return "must be a list of at most two rooms"
    for c in v:
        if not isinstance(c, dict) or set(c) != {"entity", "label"} or _entity("climate")(c["entity"]) or _text(c["label"]) or not c["label"] or "<" in c["label"]:
            return 'each room looks like { entity = "climate.hall", label = "Hall" }'
    return None


def _logins(v):
    return None if isinstance(v, list) and all(isinstance(x, str) and re.fullmatch(r"[^\s,\"'$`\\]+@[^\s,\"'$`\\]+", x) for x in v) else "must be a list of Tailscale logins such as you@example.com"


WAKE_WORDS = {"nocti": "nocti", "okay nocti": "okay_nocti", "hey jarvis": "hey_jarvis"}      # setting -> model; "nocti" also hears "hey nocti", "listen, nocti" and so on
WAKE_WORD_BEFORE = "hey jarvis"         # settings from before there was a choice do not name one: these people say "Hey Jarvis", and an update must not change that

SCHEMA = {
    "host": {"lan_ip": _ip, "timezone": _zone, "data_dir": _path},
    "echo": {"ip": _ip, "mac": _maybe(_mac), "usb_serial": _maybe(lambda v: None if re.fullmatch(r"[A-Za-z0-9]+", str(v)) else "must be letters and digits"), "volume_cap": _num(1, 15), "auto_dim": _flag},
    "home_assistant": {"run_container": _flag, "config_dir": _path, "weather_entity": _entity("weather"), "calendar_entity": _maybe(_entity("calendar")), "light_entity": _maybe(_entity("light")),
                       "notify_service": _maybe(_name), "climate": _climate},
    "assistant": {"spoken_ack": _text, "wake_word": lambda v: None if isinstance(v, str) and v in WAKE_WORDS else "must be one of: " + ", ".join(f'"{w}"' for w in WAKE_WORDS), "wake_model": lambda v: None if v in ("builtin", "own") else 'must be "builtin" or "own"', "conversation": _flag, "followup_seconds": _num(3, 20), "spotify_device": _text, "keep_heard_text": _flag},
    "local_model": {"enabled": _flag, "server": lambda v: None if v in ("own", "builtin") else 'must be "own" or "builtin"', "port": _num(1024, 65535), "model": _maybe(lambda v: None if re.fullmatch(r"[^\s,\"'$`\\]+", str(v)) else "must be the server's model name")},
    "claude": {"enabled": _flag, "program": lambda v: None if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._/~-]+", v) else "must be a program name or path", "show_sessions": _flag},
    "search": {"searxng_url": _maybe(_url("https?"))},
    "tv": {"enabled": _flag, "remote_entity": _maybe(_entity("remote")), "player_entity": _maybe(_entity("media_player")), "name": _text, "ip": _maybe(_ip), "mac": _maybe(_mac), "youtube_handle": _text, "disney_profile": _label},
    "dog_camera": {"enabled": _flag, "device": _maybe(_name), "camera_entity": _maybe(_entity("camera")), "phone_wifi_sensor": _maybe(_entity("sensor")), "home_wifi": _maybe(_text), "bark_alerts": _flag},
    "phone_remote": {"enabled": _flag, "public_origin": _maybe(lambda v: None if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?", str(v)) else "must look like https://my-pc.example.ts.net:8443"), "allowed_users": _logins},
}
NEEDED_WHEN_ON = {"local_model": ("model",), "tv": ("remote_entity", "player_entity", "ip", "mac"), "dog_camera": ("device", "camera_entity"), "phone_remote": ("public_origin", "allowed_users")}


def load():
    """-> (settings, list of problems). Missing values come from the example file, except the wake word: see WAKE_WORD_BEFORE."""
    with open(ROOT / "config" / "settings.example.toml", "rb") as f:
        cfg = tomllib.load(f)
    p = CONF / "settings.toml"
    try:
        with open(p, "rb") as f:
            own = tomllib.load(f)
    except FileNotFoundError:
        raise Problem(f"there is no {p}; run: python3 setup/echo_setup.py init") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise Problem(f"{p} cannot be read: {e}") from None
    cfg["assistant"]["wake_word"] = WAKE_WORD_BEFORE            # the user's own choice, if there is one, replaces it below
    bad = []
    for sec, vals in own.items():
        if sec not in SCHEMA or not isinstance(vals, dict):
            bad.append(f"[{sec}] is not a known section")
            continue
        for k, v in vals.items():
            if k not in SCHEMA[sec]:
                bad.append(f"[{sec}] {k} is not a known setting")
            else:
                cfg[sec][k] = v
    for sec, checks in SCHEMA.items():
        off = cfg[sec].get("enabled") is False
        for k, check in checks.items():
            v = cfg[sec][k]
            if v == "" and (sec, k) in (("host", "lan_ip"), ("echo", "ip")):
                bad.append(f"[{sec}] {k} is empty; it is needed")
                continue
            why = check(v)
            if why:
                bad.append(f"[{sec}] {k} {why}")
            elif not off and k in NEEDED_WHEN_ON.get(sec, ()) and v in ("", []):
                bad.append(f"[{sec}] {k} is needed when enabled = true")
    lm = cfg["local_model"]
    if lm["enabled"] is True and lm["server"] == "builtin" and local_model.read_note(CONF).get("model") != lm["model"]:
        bad.append("[local_model] this model was not set up on this computer; run: python3 setup/echo_setup.py model")
    try:                                            # find-echo's note: the Echo moved from the address in the settings to another
        moved = json.loads((CONF / "echo-moved.json").read_text())
        if moved["from"] == cfg["echo"]["ip"] and not _ip(moved["to"]):
            cfg["echo"]["ip"] = moved["to"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if cfg["host"]["lan_ip"] and cfg["host"]["lan_ip"] == cfg["echo"]["ip"]:
        bad.append("[echo] ip is the same as [host] lan_ip")
    for what, p in (("this folder", ROOT), ("the settings folder", CONF), ("the services folder", UNITS)):
        if not re.fullmatch(r"[A-Za-z0-9._/+-]+", str(p)):
            bad.append(f"{what} is {p}; systemd needs a path of plain letters, digits and . _ + - only")
    if cfg["dog_camera"].get("bark_alerts") is True and not (cfg["dog_camera"]["phone_wifi_sensor"] and cfg["dog_camera"]["home_wifi"] and cfg["home_assistant"]["notify_service"]):
        bad.append("[dog_camera] bark_alerts needs phone_wifi_sensor, home_wifi and [home_assistant] notify_service")
    return cfg, bad


def secret_token(problems):
    """The Home Assistant token, or '' with the reason added. Never printed."""
    p = CONF / "secrets.env"
    try:
        st = p.stat()
    except FileNotFoundError:
        problems.append(f"there is no {p}; run init, then put your Home Assistant token in it")
        return ""
    if st.st_mode & 0o077 or st.st_uid != os.getuid():
        problems.append(f"{p} can be read by others; run: chmod 600 {p}")
        return ""
    for line in p.read_text().splitlines():
        if line.startswith("HA_TOKEN="):
            t = line.split("=", 1)[1].strip()
            if re.fullmatch(r"[A-Za-z0-9._-]{20,}", t):
                return t
    problems.append(f"HA_TOKEN in {p} is empty or not a token (Home Assistant: your profile, Security, Long-lived access tokens)")
    return ""


def expand(p):
    return str(Path(p).expanduser())


def environment(cfg):
    """Everything the services read, as NAME -> value."""
    h, e, ha, a = cfg["host"], cfg["echo"], cfg["home_assistant"], cfg["assistant"]
    tv, dog, pr, lm, cl = cfg["tv"], cfg["dog_camera"], cfg["phone_remote"], cfg["local_model"], cfg["claude"]
    data, onoff = expand(h["data_dir"]), lambda b: "on" if b else "off"
    bark = dog["enabled"] and dog["bark_alerts"]
    note = local_model.read_note(CONF) if builtin_model(cfg) else {}
    env = {
        "ECHO_ROOT": ROOT, "ECHO_DATA_DIR": data, "ECHO_ENV_FILE": CONF / "secrets.env", "ECHO_UID": os.getuid(), "ECHO_GID": os.getgid(), "ECHO_TIMEZONE": h["timezone"], "ECHO_TZ": h["timezone"], "ECHO_AGENDA_TZ": h["timezone"], "ECHO_WAKE_CONTAINER": "echo-assistant-openwakeword-1", "ECHO_WAKE_NAMES": WAKE_WORDS[a["wake_word"]], "ECHO_WAKE_MODEL": a["wake_model"] if a["wake_word"] == "hey jarvis" else "own",
        "PATH": f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "ECHO_HOST_IP": h["lan_ip"], "ECHO_LAN_BROADCAST": str(ipaddress.ip_network(h["lan_ip"] + "/24", strict=False).broadcast_address),
        "ECHO_IP": e["ip"], "ECHO_SERIAL_USB": e["usb_serial"], "ECHO_SERIAL_WIFI": e["ip"] + ":5555", "ECHO_SERIAL": e["ip"] + ":5555",
        "ECHO_HARD_VOLUME_CAP": e["volume_cap"], "ECHO_VOICE_VOLUME_CAP": e["volume_cap"], "PR_VOLUME_CAP": e["volume_cap"],
        "ECHO_WALLPANEL_TOPIC": TOPIC, "ECHO_HA_CONFIG_DIR": expand(ha["config_dir"]), "ECHO_HA_URL": "http://127.0.0.1:8123", "ECHO_HA_LAN_URL": f"http://{h['lan_ip']}:8123",
        "BRIDGE_ALLOWED_ORIGINS": f"https://{h['lan_ip']}:8443,http://{h['lan_ip']}:8123",
        "ECHO_WEATHER_ENTITY": ha["weather_entity"], "ECHO_AGENDA": onoff(ha["calendar_entity"]), "ECHO_AGENDA_ENTITY": ha["calendar_entity"] or "calendar.none", "ECHO_LIGHT_ENTITY": ha["light_entity"],
        "HA_ALERT_SERVICE": ha["notify_service"], "ECHO_CHIME": 1 if a["spoken_ack"] else 0, "ECHO_ACK_TEXT": a["spoken_ack"], "ECHO_CONVERSATION": onoff(a["conversation"]), "ECHO_FOLLOWUP_S": a["followup_seconds"],
        "ECHO_FOLLOWUP_MAX": 20, "ECHO_SPOTIFY_DEVICE": a["spotify_device"], "ECHO_WAKE_STT_GATE": "on", "ECHO_WAKE_GATE_TIMEOUT_S": "3.5", "ECHO_MEM": 0,
        "ECHO_LOCAL_TIER": onoff(lm["enabled"] or cl["enabled"]), "ECHO_LOCAL_CHAT": onoff(lm["enabled"]), "ECHO_BRAIN": onoff(lm["enabled"]), "ECHO_LOCAL_RESPECT_LEASE": "off",
        "ECHO_LOCAL_ENDPOINTS": f"{lm['port']}:{lm['model'] or 'none'}", "ECHO_CLAUDE_DEADLINE_S": 15, "ECHO_BRAIN_TIMEOUT_S": note.get("wait_s", 4),
        "BRIDGE_CLAUDE": onoff(cl["enabled"]), "BRIDGE_SESSIONS": onoff(cl["enabled"] and cl["show_sessions"]), "ECHO_LOG_TEXT": onoff(a["keep_heard_text"]), "ECHO_TTS_DISK_CACHE": f"{Path.home()}/.cache/echo-listener/tts" if a["keep_heard_text"] else "", "ECHO_HEARD_LOG": f"{Path.home()}/.local/state/echo-listener/heard.jsonl" if a["keep_heard_text"] else "", "CLAUDE_BIN": expand(cl["program"]) if cl["program"].startswith("~") else cl["program"],
        "ECHO_LOOKUP": onoff(cfg["search"]["searxng_url"]), "ECHO_SEARX_URL": cfg["search"]["searxng_url"],
        "TTS_PORT": 10201, "TTS_MODELS_DIR": f"{data}/models/tts", "ECHO_BARK_MODEL": f"{data}/models/yamnet/yamnet.tflite", "ECHO_BARK_PYTHON": f"{data}/venvs/bark/bin/python",
        "ECHO_OCR_PYTHON": f"{data}/venvs/ocr/bin/python", "ECHO_AUTODIM_LOG": f"{data}/autodim.log", "ECHO_AUTODIM_STATE": f"{data}/autodim.state.json", "ECHO_AUTODIM_OFF_FILE": f"{data}/autodim.off",
        "ECHO_TV": onoff(tv["enabled"]), "ECHO_TV_HUSH": onoff(tv["enabled"]), "ECHO_LOUD": onoff(tv["enabled"]), "PR_TV": onoff(tv["enabled"]), "ECHO_TV_SCREEN": "off",
        "ECHO_DOGCAM": onoff(dog["enabled"]), "ECHO_BARK": onoff(bark), "ECHO_EARS": onoff(bark), "PR_PUBLIC_ORIGIN": pr["public_origin"] or "https://off.invalid", "PR_ALLOWED_USERS": ",".join(pr["allowed_users"]),
        "PR_TABS": ",".join(["talk", "music"] + ["tv"] * tv["enabled"] + ["dog"] * dog["enabled"]),
    }
    if tv["enabled"]:
        env |= {"ECHO_TV_REMOTE": tv["remote_entity"], "ECHO_TV_PLAYER": tv["player_entity"], "ECHO_TV_NAME": tv["name"], "ECHO_TV_IP": tv["ip"], "ECHO_TV_MAC": tv["mac"].lower(), "ECHO_TV_ADB": tv["ip"] + ":5555", "ECHO_TV_ONE": "on", "ECHO_TV_YOUTUBE_HANDLE": tv["youtube_handle"] or "none set", "ECHO_TV_DISNEY_PROFILE": tv["disney_profile"] or "none set"}
    if dog["enabled"]:
        env |= {"DOGCAM_DEVICE": dog["device"], "PR_HA_DEVICE": dog["device"], "PR_HA_PTZ": dog["device"] + "_ptz", "ECHO_DOGCAM_PRIVACY": f"switch.{dog['device']}_privacy_mode", "PR_HA_CAMERA": dog["camera_entity"],
                "DOGCAM_PHONE": dog["phone_wifi_sensor"], "ECHO_BARK_SENSOR": dog["phone_wifi_sensor"], "DOGCAM_HOME_SSID": dog["home_wifi"], "ECHO_BARK_HOME_SSID": dog["home_wifi"],
                "DOGCAM_NOTIFY": ha["notify_service"], "ECHO_BARK_NOTIFY": ha["notify_service"], "PR_CAMERA_SOURCE": "reolink", "PR_CAMERA_SMOOTH": 1,
                "DOGCAM_URL": (pr["public_origin"] or "https://off.invalid") + "/#dogcam", "ECHO_BARK_URL": (pr["public_origin"] or "https://off.invalid") + "/#dogcam"}
    return {k: str(v) for k, v in env.items()}


def builtin_model(cfg):
    return cfg["local_model"]["enabled"] and cfg["local_model"]["server"] == "builtin"


def model_command(cfg):
    """echo-model.service's command line, or '' when that service is not wanted."""
    note = local_model.read_note(CONF) if builtin_model(cfg) else {}
    if not note:
        return ""
    folder = Path(expand(cfg["host"]["data_dir"])) / "models" / "llm"
    return " ".join(local_model.server_args(folder, local_model.BY_ID[note["model"]], note["device"], cfg["local_model"]["port"], note["threads"]))


def units_wanted(cfg):
    out = ["echo-listener.service", "echo-bridge.service", "echo-tts.service", "echo-adb.service", "echo-health.service", "echo-health.timer"]
    out += ["echo-autodim.service"] * cfg["echo"]["auto_dim"] + ["echo-find.service", "echo-find.timer"] * bool(cfg["echo"]["mac"])
    out += ["echo-model.service"] * builtin_model(cfg)
    return out + ["echo-dog-camera.service"] * cfg["dog_camera"]["enabled"] + ["echo-phone-remote.service"] * cfg["phone_remote"]["enabled"]


# ------------------------------------------------------------------ what install writes
def fill(text, values):
    def f(m):
        if m.group(1) not in values:
            raise Problem(f"template names an unknown value {m.group(1)}")
        return values[m.group(1)]
    return re.sub(r"@([A-Z_]{3,})@", f, text)


def mqtt_password_line(password):
    """mosquitto_passwd's own format: $7$ = PBKDF2 with SHA-512."""
    salt, rounds = secrets.token_bytes(12), 101
    key = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, rounds, 64)
    return f"echoshow:$7${rounds}${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}\n"


def files_for(cfg, token):
    """-> {path: (bytes, mode)} for everything that depends only on the settings."""
    env = environment(cfg)
    data, www = Path(env["ECHO_DATA_DIR"]), Path(env["ECHO_HA_CONFIG_DIR"]) / "www"
    names = env | {"ROOT": str(ROOT), "CONF": str(CONF), "DATA": str(data), "MODEL_COMMAND": model_command(cfg), "MODEL_PORT": str(cfg["local_model"]["port"]), "CLIMATE_ROWS": "".join(f"[\\'{c['entity']}\\',C]," for c in cfg["home_assistant"]["climate"])}
    out = {CONF / "echo.env": ("# written by echo_setup.py from settings.toml; do not edit\n" + "".join(f'{k}="{v}"\n' for k, v in sorted(env.items())), 0o600)}
    for u in units_wanted(cfg):
        out[UNITS / u] = (fill((TEMPLATES / "units" / u).read_text(), names), 0o644)
    out[data / "nginx" / "conf.d" / "default.conf"] = (fill((TEMPLATES / "nginx.conf").read_text(), names), 0o644)
    out[data / "nginx" / "tls" / "lan-allow.inc"] = (fill((TEMPLATES / "lan-allow.inc").read_text(), names), 0o644)
    out[data / "nginx" / "tls" / "ha-token.inc"] = (f'proxy_set_header Authorization "Bearer {token}";\n', 0o600)
    out[data / "mosquitto" / "config" / "mosquitto.conf"] = ((TEMPLATES / "mosquitto.conf").read_text(), 0o644)
    out[data / "mosquitto" / "config" / "acl"] = (fill((TEMPLATES / "mosquitto.acl").read_text(), names), 0o600)
    for p in PAGES:
        out[www / p] = ((ROOT / "web" / p).read_bytes(), 0o644)
    for p in sorted((ROOT / "web" / "weather3").iterdir()):
        if p.suffix in (".js", ".webp"):
            out[www / "weather3" / p.name] = (p.read_bytes(), 0o644)
    out[www / "echo-config.js"] = ("window.ECHO_CONFIG = " + json.dumps({"weather": cfg["home_assistant"]["weather_entity"], "climate": cfg["home_assistant"]["climate"]}) + ";\n", 0o644)
    for p in ("fetch_news.py", "mqtt_pub.py", "ask_claude.py"):
        out[www.parent / "scripts" / p] = ((ROOT / "ha-scripts" / p).read_bytes(), 0o755)
    out[www.parent / "packages" / "echo_assistant.yaml"] = (ha_package(cfg, env), 0o644)
    return {p: (c.encode() if isinstance(c, str) else c, m) for p, (c, m) in out.items()}


def ha_package(cfg, env):
    t = (TEMPLATES / "ha_package.yaml").read_text()
    keep = {"LIGHT": bool(cfg["home_assistant"]["light_entity"]), "CLAUDE": cfg["claude"]["enabled"]}
    for name, on in keep.items():
        t = re.sub(rf"(?ms)^# BEGIN {name}\n(.*?)^# END {name}\n", (lambda m: m.group(1)) if on else "", t)
    return fill(t, env)


def digest(b):
    return hashlib.sha256(b).hexdigest()


def read_manifest():
    try:
        return json.loads((CONF / "installed.json").read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        raise Problem(f"nothing was changed: {CONF / 'installed.json'}, the list of what was installed, is damaged. Delete it, then run: python3 setup/echo_setup.py install --replace") from None


def write(path, content, mode):
    """Through a new file and one rename, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())        # a power cut must not leave an empty file under the new name
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(*cmd, timeout=60, **kw):
    """Never raises: a missing program is 127 and one that hangs is 124, as in a shell."""
    cmd = [str(c) for c in cmd]
    try:
        return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, **kw)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"the program {cmd[0]} is missing")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]} did not answer within {timeout:g} seconds")


@contextlib.contextmanager
def one_at_a_time():
    """The timer that follows the Echo runs install, too. The lock is on the settings folder itself and ends with this program."""
    if not CONF.is_dir():
        yield
        return
    fd = os.open(CONF, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another echo_setup.py is already running; try again when it is done") from None
        yield
    finally:
        os.close(fd)


def systemctl(*args):
    r = run("systemctl", "--user", *args, timeout=300)      # the voice service may take 90 seconds to start
    if r.returncode:
        raise Problem(f"systemctl {' '.join(args)}: {r.stderr.strip()[:300]}")


# ------------------------------------------------------------------ commands
def cmd_init(_a):
    CONF.mkdir(parents=True, mode=0o700, exist_ok=True)
    for src, dst, mode in (("settings.example.toml", "settings.toml", 0o644), ("secrets.example.env", "secrets.env", 0o600)):
        if (CONF / dst).exists():
            print(f"kept     {CONF / dst}")
        else:
            text = (ROOT / "config" / src).read_text()
            here = os.path.realpath("/etc/localtime").partition("/zoneinfo/")[2]
            if here and not _zone(here):        # this computer's own zone instead of the example's UTC
                text = text.replace('timezone = "UTC" ', f'timezone = "{here}" ', 1)
            write(CONF / dst, text.encode(), mode)
            print(f"wrote    {CONF / dst}")
    print("Fill in both, then run: python3 setup/echo_setup.py check")


def checked(programs=True):
    cfg, bad = load()
    token = secret_token(bad)
    if programs:
        bad += prerequisites.missing_programs()
        if cfg["claude"].get("enabled") is True and not shutil.which(claude := expand(str(cfg["claude"]["program"]))):
            bad.append(f"the program {claude} is missing (Claude Code)")
    return cfg, token, bad


def machine_problems(cfg):
    """What this computer lacks. Asked only when the settings are right."""
    env = environment(cfg)
    found = [readiness.processor_problem(), readiness.address_problem(env["ECHO_HOST_IP"])]
    if not (Path(env["ECHO_DATA_DIR"]) / "models").exists():       # the first time only: later the space is already used
        found.append(readiness.space_problem(env["ECHO_DATA_DIR"]))
    return [p for p in found if p] + readiness.busy_ports(readiness.ports(env["ECHO_HOST_IP"], cfg["home_assistant"]["run_container"], cfg["phone_remote"]["enabled"], cfg["dog_camera"]["enabled"],
                                                                                   cfg["local_model"]["port"] if "echo-model.service" in units_wanted(cfg) else None))


def cmd_check(a):
    cfg, _token, bad = checked(programs=not a.quiet)
    if not a.quiet:
        settings_right = not bad
        bad += prerequisites.missing_uv() + prerequisites.docker_problems() + [p for p in [readiness.session_problem()] if p]
        if settings_right:
            bad += machine_problems(cfg)
    for b in bad:
        print("problem:", b, file=sys.stderr)
    if bad:
        raise SystemExit(2)
    if not a.quiet:
        print("The settings are complete, and this computer is ready.")


def compose_command(cfg):
    profile = ["--profile", "homeassistant"] if cfg["home_assistant"]["run_container"] else []
    return ["docker", "compose", "--env-file", str(CONF / "echo.env"), "-f", str(TEMPLATES / "compose.yaml"), *profile]


def start_services(cfg, data, todo):
    on = units_to_enable(cfg)
    systemctl("enable", *on)
    # systemd refuses a service that started five times in five minutes. That is meant for one that keeps failing, not for somebody who tries settings, so the
    # count begins again. It complains about a service that never ran, which is no problem.
    run("systemctl", "--user", "reset-failed", *on)
    systemctl("restart", *[u for u in on if u != "echo-model.service"])           # in one call, so that systemd keeps the units' order
    if "echo-model.service" in on:      # it reads its instructions first, up to a few minutes without a graphics card: nobody waits for that
        systemctl("restart", "--no-block", "echo-model.service")
    print("- services: started")
    if any(data / "nginx" in p.parents for _w, p in todo):
        r = run("docker", "exec", "echo-assistant-nginx-1", "nginx", "-s", "reload")
        print("- pages: " + ("nginx reloaded" if r.returncode == 0 else "nginx is not running yet"))


def units_to_enable(cfg):
    """A service with a timer is started by it."""
    wanted = units_wanted(cfg)
    return [u for u in wanted if not (u.endswith(".service") and u.replace(".service", ".timer") in wanted)]


def restart_hint(todo):
    if any(p.name == "echo_assistant.yaml" for _w, p in todo):
        print("- Home Assistant: restart it if it is running (Settings, System, the power button)")


def wake_word_hint(cfg):
    """For those who installed before there was a choice, until they make one."""
    p = CONF / "settings.toml"
    with open(p, "rb") as f:
        if "wake_word" in tomllib.load(f).get("assistant", {}):
            return
    print(f'''- the wake word: yours is still "Hey Jarvis". New installations answer to "Okay Nocti", "Hey Nocti" or just "Nocti" (NOK-tee). To change to that,
  put   wake_word = "nocti"   under [assistant] in {p}, then run
    python3 setup/echo_setup.py install --start
    {' '.join(compose_command(cfg))} up -d
  To keep "Hey Jarvis" and not see this again, put   wake_word = "{WAKE_WORD_BEFORE}"   there.''')


def cmd_install(a):
    done = put_in_place(a)
    if done is None:
        return
    cfg, data, www, todo = done
    print("\nWritten. What is left:")
    if not (www / "configuration.yaml").exists() or "packages" not in (www / "configuration.yaml").read_text(errors="replace"):
        print(f"- in {www / 'configuration.yaml'}, under homeassistant:, add   packages: !include_dir_named packages")
    print(f"- containers:  {' '.join(compose_command(cfg))} up -d")
    if a.start:
        start_services(cfg, data, todo)
    else:
        print(f"- services:    systemctl --user enable --now {' '.join(units_to_enable(cfg))}")
    if not prerequisites.lingering():
        print('- to start the services without logging in:  sudo loginctl enable-linger "$USER"')
    restart_hint(todo)
    wake_word_hint(cfg)
    print("- then:        python3 setup/echo_setup.py doctor")


def put_in_place(a):
    """Write what changed. -> (settings, data folder, Home Assistant's folder, what was written), or None after a dry run."""
    cfg, token, bad = checked(programs=not a.dry_run)
    if bad:
        raise Problem("nothing was changed. Fix these first:\n  " + "\n  ".join(bad))
    wanted, old = files_for(cfg, token), read_manifest()
    data = Path(environment(cfg)["ECHO_DATA_DIR"])
    www = Path(environment(cfg)["ECHO_HA_CONFIG_DIR"])
    todo, foreign = [], []
    for p, (content, mode) in wanted.items():
        if p.is_symlink():
            raise Problem(f"nothing was changed: {p} is a link")
        try:
            have = p.read_bytes()
        except FileNotFoundError:
            todo.append(("new", p))
            continue
        except OSError as e:
            raise Problem(f"nothing was changed: {p}: {e.strerror}") from None
        if have != content or stat.S_IMODE(p.stat().st_mode) != mode:
            todo.append(("change", p))
            if old.get(str(p)) != digest(have) and have != content:
                foreign.append(p)
    gone = [Path(p) for p in old if Path(p) not in wanted and Path(p).exists()]
    if foreign and not a.replace:
        raise Problem("nothing was changed. These files exist and were not written by this installer, or were edited since; --replace keeps a copy and goes on:\n  " + "\n  ".join(map(str, foreign)))
    for d in {p.parent for p in wanted}:
        while not d.exists():
            d = d.parent
        if not os.access(d, os.W_OK):
            raise Problem(f"nothing was changed: you cannot write in {d}. If another program (such as a Home Assistant container) owns it, make yourself the owner first")
    for what, p in todo:
        print(f"{what:8} {p}")
    for p in gone:
        print(f"remove   {p}")
    if not todo and not gone:
        print("Everything is already in place.")
    for p in machine_problems(cfg):
        print(f"warning: {p}")
    if a.dry_run:
        print("Dry run: nothing was changed.")
        return
    no_session = readiness.session_problem()
    if no_session:
        raise Problem(f"nothing was changed: {no_session}")
    CONF.mkdir(parents=True, mode=0o700, exist_ok=True)
    new = dict(old)
    for _what, p in todo:
        content, mode = wanted[p]
        if p in foreign:
            keep, n = p.with_name(p.name + ".before-echo-assistant"), 1
            while keep.exists():            # the first copy is the original; it is never overwritten
                n += 1
                keep = p.with_name(f"{p.name}.before-echo-assistant-{n}")
            shutil.copy2(p, keep)
            print(f"copy     {keep}")
        write(p, content, mode)
        new[str(p)] = digest(content)
        write(CONF / "installed.json", json.dumps(new, indent=1).encode(), 0o600)       # after each file: a stopped run can be finished or undone
    for p in gone:
        if p.name.endswith((".service", ".timer")):
            systemctl("disable", "--now", p.name)
        if digest(p.read_bytes()) == old[str(p)]:
            p.unlink()
            put_back(p)
        else:
            print(f"keep     {p} (changed since it was installed)")
        new.pop(str(p))
    for p, (content, _m) in wanted.items():
        new[str(p)] = digest(content)
    write(CONF / "installed.json", json.dumps(new, indent=1).encode(), 0o600)
    one_time(cfg, data)
    systemctl("daemon-reload")
    return cfg, data, www, todo


def put_back(p):
    """The file that --replace moved out of the way, if there was one."""
    before = p.with_name(p.name + ".before-echo-assistant")
    if before.exists() and not p.exists():
        os.replace(before, p)
        print(f"put back {p}")


HA_FIRST = """default_config:
homeassistant:
  packages: !include_dir_named packages
automation: !include automations.yaml
script: !include scripts.yaml
scene: !include scenes.yaml
"""


def filled(p):
    return p.exists() and p.stat().st_size > 0


def one_time(cfg, data):
    """Things made once and kept: the certificate, the Echo's MQTT password, empty folders."""
    for d in ("mosquitto/data", "mosquitto/log", "models", "venvs", "tmp"):
        (data / d).mkdir(parents=True, exist_ok=True)
    ha = Path(expand(cfg["home_assistant"]["config_dir"]))
    if cfg["home_assistant"]["run_container"] and not (ha / "configuration.yaml").exists():
        for name, text in (("automations.yaml", "[]\n"), ("scripts.yaml", ""), ("scenes.yaml", ""), ("configuration.yaml", HA_FIRST)):
            if not (ha / name).exists():
                write(ha / name, text.encode(), 0o644)
        print(f"made     a first Home Assistant configuration in {ha}")
    pw, line = CONF / "mqtt-echo.pass", data / "mosquitto" / "config" / "passwd"
    if not filled(pw) or not filled(line):
        if not filled(pw):
            write(pw, secrets.token_urlsafe(24).encode() + b"\n", 0o600)
        write(line, mqtt_password_line(pw.read_text().strip()).encode(), 0o600)
        print(f"made     the Echo's MQTT password: {pw} (enter it in WallPanel, see docs/install.md)")
    tls = data / "nginx" / "tls"
    if not filled(tls / "cert.pem") or not filled(tls / "key.pem"):
        with tempfile.TemporaryDirectory(dir=tls) as t:             # mode 700; both files arrive complete or not at all
            r = run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-subj", "/CN=echo-assistant", "-keyout", f"{t}/key.pem", "-out", f"{t}/cert.pem")
            if r.returncode:
                raise Problem("openssl could not make the certificate: " + r.stderr.strip()[-200:])
            for name in ("key.pem", "cert.pem"):
                write(tls / name, Path(t, name).read_bytes(), 0o600)
        print("made     the certificate for the Echo's pages")


def cmd_uninstall(a):
    old = read_manifest()
    if not old:
        print("Nothing is installed.")
        return
    # only those with a file: systemctl stops none of them when one name does not exist
    units = [Path(p).name for p in old if p.endswith((".service", ".timer")) and Path(p).exists()]
    if units:
        print("stop    ", " ".join(units))
    kept = []
    for p in map(Path, old):
        if not p.exists():
            continue
        if digest(p.read_bytes()) != old[str(p)]:
            kept.append(p)
        else:
            print(f"remove   {p}")
    for p in kept:
        print(f"keep     {p} (changed since it was installed)")
    if a.dry_run:
        print("Dry run: nothing was changed.")
        return
    if units:
        r = run("systemctl", "--user", "disable", "--now", *units, timeout=300)
        if r.returncode:                # without their files the services would run on, and nothing could stop them by name
            raise Problem(f"nothing was changed: the services could not be stopped: {readiness.session_problem() or r.stderr.strip()[:300]}")
    for p in map(Path, old):
        if p.exists() and p not in kept:
            p.unlink()
        put_back(p)
    (CONF / "installed.json").unlink()
    run("systemctl", "--user", "daemon-reload")
    print(f"Done. Your settings ({CONF}), models, notes and Home Assistant's data are still there. Containers: docker compose -p echo-assistant down")


MODELS = [   # (folder under models/, file, sha256, bytes, address)
    ("tts/kokoro", "kokoro-v1.0.onnx", "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5", 325532387, "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"),
    ("tts/kokoro", "voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d", 28214398, "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"),
    ("yamnet", "yamnet.tflite", "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf", 4126810, "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"),
]
SPEECH = "https://huggingface.co/csukuangfj/" + WHISPER + "/resolve/84b478d541cdbf0c296a7ab5f1e20a6f8f998114/"      # one fixed commit: the project replaces its release archives in place
MODELS += [("whisper/" + WHISPER, name, want, size, SPEECH + name) for name, want, size in (
    ("encoder.int8.onnx", "92a10bd9c23936ea0566c29f963bc57c2a5df4261b6a8921c39abea66557ca8b", 652282309),
    ("decoder.int8.onnx", "4d097bae3bac5c96018d5293ba39f1b657296102b142affda40378f38b020f41", 7257753),
    ("joiner.int8.onnx", "77a29f3e5ac7d37074e0af465391b80f314015d5b97f0f90c6c7767f1d56f428", 1739080),
    ("tokens.txt", "ec182b70dd42113aff6c5372c75cac58c952443eb22322f57bbd7f53977d497d", 9384))]


def download(url, dest, want, size):
    """url: one https address, or several that offer the same file."""
    try:
        downloads.fetch(url, dest, want, size, say=lambda text: print(text, flush=True))
    except downloads.DownloadError as e:
        raise Problem(str(e)) from None


def data_folder():
    """-> (settings, the data folder); the other settings may still be incomplete."""
    cfg, bad = load()
    wrong = [b for b in bad if b.startswith("[host] data_dir") or "enabled" in b.split(" must")[0]]
    if wrong:
        raise Problem("\n  ".join(wrong))
    return cfg, Path(expand(cfg["host"]["data_dir"]))


def cmd_models(_a):
    _cfg, data = data_folder()
    root = data / "models"
    for folder, name, want, size, url in MODELS:
        p = root / folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and file_digest(p) == want:
            print(f"ok       {p}")
        else:
            download(url, p, want, size)


def python_version(python):
    return run(python, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])").stdout.strip()


def cmd_model(a):
    cfg, bad = load()
    bad = [b for b in bad if not b.startswith("[local_model]")]
    if bad and not a.show:
        raise Problem("fix the settings first:\n  " + "\n  ".join(bad))
    try:
        changed = local_model.command(a, cfg, CONF, write)
    except local_model.Problem as e:
        raise Problem(str(e)) from None
    if changed and a.off:
        print("The local model is off after: python3 setup/echo_setup.py install --start")


def cmd_venvs(_a):
    cfg, data = data_folder()
    if bad := prerequisites.missing_uv():
        raise Problem(bad[0])
    root = data / "venvs"
    req = ROOT / "setup" / "requirements"
    want = {"main": req / "main.lock", "tts": req / "tts.lock"}
    if cfg["dog_camera"]["enabled"] and cfg["dog_camera"]["bark_alerts"]:
        want["bark"] = ROOT / "echo-listener" / "bark-requirements.lock"
    if cfg["tv"]["enabled"]:
        want["ocr"] = ROOT / "echo-listener" / "ocr-requirements.lock"
    for name, lock in want.items():
        print(f"packages {root / name}", flush=True)
        if (root / name).is_symlink():
            raise Problem(f"{root / name} is a link; it must be a folder of this installer's own")
        unfinished = root / f"{name}.unfinished"        # here while uv works: it takes a package that it was stopped in the middle of for a complete one
        if unfinished.exists() or python_version(root / name / "bin" / "python") != PYTHON:        # or not there, or its Python was removed or replaced
            if (root / name).exists():
                print(f"broken   {root / name}: making it again", flush=True)
                shutil.rmtree(root / name)
        root.mkdir(parents=True, exist_ok=True)
        write(unfinished, b"", 0o644)
        if not (root / name).exists():
            r = run("uv", "venv", "--quiet", "--python", PYTHON, root / name, timeout=None)
            if r.returncode:
                raise Problem("uv venv: " + r.stderr.strip()[-400:])
        r = run("uv", "pip", "sync", "--quiet", "--python", root / name / "bin" / "python", "--require-hashes", "--only-binary", ":all:", lock, timeout=None)
        if r.returncode:
            raise Problem("uv pip sync: " + r.stderr.strip()[-400:])
        unfinished.unlink()


def cmd_update(a):
    """Change this folder's files to a release, then let the new files do the rest: they know best what they need."""
    if a.finish:
        return finish_update()
    if a.to:
        updates.number(a.to)
    if not shutil.which("git"):
        raise Problem(f"missing: git; {prerequisites.how_to_get(['git'], prerequisites.distribution())}")
    now, note = updates.current(ROOT), updates.read_note(CONF)
    updates.need_clone(ROOT)
    if a.check:
        tag = updates.newest(ROOT)
        newer = updates.number(tag) > updates.number(now)
        print(f"This is {now}. " + (f"The newest is {tag}: {updates.PAGE}{tag}\nTo get it: python3 setup/echo_setup.py update" if newer else "It is the newest version."))
        if note:
            print(f"The update to {note['to']} is not finished: run update again.")
        return None
    tag = a.to or updates.newest(ROOT)
    if not a.to and updates.number(tag) < updates.number(now):
        tag = now
    if tag == now and note.get("to") != now:
        print(f"You have {now}" + (" already." if a.to else ", the newest version."))
        return None
    updates.need_unedited(ROOT)
    installed = bool(read_manifest())
    if installed:
        _cfg, _token, bad = checked()
        if bad := bad + prerequisites.missing_uv():
            raise Problem("nothing was changed. Fix these first:\n  " + "\n  ".join(bad))
    if tag != now:
        print(f"{now} -> {tag}. What is new: {updates.PAGE}{tag}", flush=True)
        updates.fetch(ROOT, tag)
        if installed:           # an update on top of an unfinished one still starts from the version that ran last
            write(CONF / updates.NOTE, json.dumps({"from": note.get("from", now), "commit": note.get("commit") or updates.commit(ROOT), "to": tag}).encode(), 0o600)
        updates.switch(ROOT, tag)
    if not installed:
        print(f"This folder is now {tag}. Nothing was installed yet: go on with docs/install.md.")
        return None
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, str(ROOT / "setup" / "echo_setup.py"), "update", "--finish"])


def finish_update():
    now, note = updates.current(ROOT), updates.read_note(CONF)
    if not note:
        raise Problem("there is no unfinished update")
    try:
        cmd_venvs(None)
        cmd_models(None)
        cfg, data, _www, todo = put_in_place(argparse.Namespace(dry_run=False, replace=False))
        print("containers", flush=True)
        for what in (["up", "-d"], ["restart", "openwakeword"]):        # restart: a running container keeps the old wake word patch, a single mounted file
            if subprocess.run([*compose_command(cfg), *what]).returncode:
                raise Problem("docker compose did not finish; its message is above")
        start_services(cfg, data, todo)
    except Problem as e:
        raise Problem(f"{e}\n\nThe files are {now} already, but not everything runs on them yet. To go on: python3 setup/echo_setup.py update\n"
                      f"To go back: python3 setup/echo_setup.py update --to {note['from']}") from None
    (CONF / updates.NOTE).unlink()
    print(f"\n{now} is installed. Your settings, notes and lists are as they were.")
    restart_hint(todo)
    if not updates.same(ROOT, note["commit"], "barge-in/spicap/spicap.c"):
        print("- the microphone program on the Echo has a new version: do step 6 of docs/install.md again")
    wake_word_hint(cfg)
    print("- waiting until everything answers", flush=True)
    end = time.monotonic() + DOCTOR_S
    while True:
        r = run(sys.executable, ROOT / "setup" / "echo_setup.py", "doctor", timeout=180)
        if r.returncode == 0 or time.monotonic() >= end:
            break
        time.sleep(5)
    if r.returncode:
        print(r.stdout)
        print(f"{now} is installed, but not everything answers. Is the Echo on? docs/troubleshooting.md has the likely causes.\n"
              f"To go back: python3 setup/echo_setup.py update --to {note['from']}")
        raise SystemExit(1)
    print("Everything answers.")


def port_open(host, port):
    import socket
    try:
        with socket.create_connection((host, port), 3):
            return True
    except OSError:
        return False


def cmd_doctor(_a):
    cfg, token, bad = checked()
    env = environment(cfg) if not bad else {}
    failed = [0]

    def say(name, ok, hint=""):
        failed[0] += not ok
        print(f"  ok    {name}" if ok else f"  FAIL  {name}" + (f" ({hint})" if hint else ""))

    print(f"Echo assistant {updates.current(ROOT)}")
    say("settings", not bad, "; ".join(bad))
    if bad:
        raise SystemExit(1)
    ip, adb = env["ECHO_IP"], ["adb", "-s", env["ECHO_SERIAL_WIFI"]]
    for u in units_wanted(cfg):
        if u.endswith(".timer") or u.replace(".service", ".timer") not in units_wanted(cfg):
            say(u, run("systemctl", "--user", "is-active", u).stdout.strip() == "active", f"journalctl --user -u {u} -n 30")
    for name, port, log in (("speech to text", 10300, "docker logs --tail 30 echo-assistant-whisper-1"), ("wake word", 10400, "docker logs --tail 30 echo-assistant-openwakeword-1"), ("voice", 10201, "journalctl --user -u echo-tts -n 30")):
        say(f"{name} answers on port {port}", probes.wyoming("127.0.0.1", port), log)
    say("MQTT answers on port 1883", probes.mqtt("127.0.0.1", 1883), "docker logs --tail 30 echo-assistant-mosquitto-1")
    for name, port in (("bridge", 5100), ("Home Assistant", 8123), ("pages (nginx)", 8443)):
        say(f"{name} answers on port {port}", port_open("127.0.0.1", port))
    say("MQTT without a password stays on this computer", not port_open(env["ECHO_HOST_IP"], 1883), "port 1883 must not be open on the network")
    password = CONF / "mqtt-echo.pass"
    say("the Echo's MQTT password is accepted on port 1884", password.exists() and probes.mqtt(env["ECHO_HOST_IP"], 1884, "echoshow", password.read_text().strip()), "docker logs --tail 30 echo-assistant-mosquitto-1")
    try:
        q = urllib.request.Request(env["ECHO_HA_URL"] + "/api/", headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(q, timeout=5) as r:
            good = r.status == 200
    except (OSError, http.client.HTTPException):
        good = False
    say("Home Assistant accepts the token", good, "make a new one and put it in secrets.env")
    up = run(*adb, "get-state").stdout.strip() == "device"
    say(f"the Echo is connected at {ip}", up, "is it on, and is network adb enabled? See docs/troubleshooting.md")
    if up:
        rules = run(*adb, "shell", "{ iptables -S INPUT; ip6tables -S INPUT | sed s/^/6/; } | grep -E -- '--dport (2971|5555|4444|8554|8000|3702) .*DROP' | sort -u | wc -l").stdout.strip()
        say("the Echo's firewall rules are set", rules.isdigit() and int(rules) >= 12, "they come back within a minute of a restart")
        say("the microphone program is on the Echo", run(*adb, "shell", "test -x /data/local/tmp/echo-mic/spicap2").returncode == 0, "see docs/install.md")
    if cfg["local_model"]["enabled"]:
        say(f"the local model answers on port {cfg['local_model']['port']}", port_open("127.0.0.1", cfg["local_model"]["port"]), "journalctl --user -u echo-model -n 30" if builtin_model(cfg) else "is your model server running?")
    print("ALL PASS" if not failed[0] else f"{failed[0]} failed")
    raise SystemExit(1 if failed[0] else 0)


def neighbours():
    """MAC -> address, from the kernel's table."""
    out = {}
    for line in run("ip", "-4", "neigh", "show").stdout.splitlines():
        f = line.split()
        if "lladdr" in f and f[-1] != "FAILED":
            out[f[f.index("lladdr") + 1].lower()] = f[0]
    return out


def cmd_find_echo(_a):
    cfg, token, bad = checked(programs=False)
    if bad:
        raise Problem("; ".join(bad))
    mac, now, host = cfg["echo"]["mac"].lower(), cfg["echo"]["ip"], cfg["host"]["lan_ip"]
    if not mac:
        raise Problem("[echo] mac is empty, so there is nothing to look for")

    def answers(ip):
        return run("adb", "-s", ip + ":5555", "get-state", timeout=15).stdout.strip() == "device"

    if answers(now):
        env = CONF / "echo.env"
        if env.exists() and f'ECHO_IP="{now}"\n' not in env.read_text():       # found before, but the install after it did not finish
            cmd_install(argparse.Namespace(dry_run=False, replace=False, start=True))
        return
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:        # one empty packet to each address fills the kernel's table; no root needed
        for a in ipaddress.ip_network(host + "/24", strict=False).hosts():
            try:
                s.sendto(b"", (str(a), 9))
            except OSError:
                pass
    time.sleep(3)
    new = neighbours().get(mac)
    if not new or new == now:
        print("the Echo is off, or at the same address and not answering")
        return
    run("adb", "connect", new + ":5555", timeout=15)
    if not answers(new):
        raise Problem(f"a device with the Echo's MAC is at {new}, but adb does not answer there; nothing was changed")
    with open(CONF / "settings.toml", "rb") as f:
        configured = tomllib.load(f)["echo"]["ip"]
    write(CONF / "echo-moved.json", json.dumps({"from": configured, "to": new}).encode(), 0o600)
    print(f"the Echo moved from {now} to {new}")
    cmd_install(argparse.Namespace(dry_run=False, replace=False, start=True))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, f in (("init", cmd_init), ("check", cmd_check), ("venvs", cmd_venvs), ("models", cmd_models), ("model", cmd_model), ("install", cmd_install), ("doctor", cmd_doctor), ("update", cmd_update), ("find-echo", cmd_find_echo), ("uninstall", cmd_uninstall)):
        p = sub.add_parser(name)
        p.set_defaults(func=f)
        if name == "check":
            p.add_argument("--quiet", action="store_true", help="print problems only, and do not look for programs")
        if name == "model":
            p.add_argument("--yes", action="store_true", help="accept what is suggested without asking")
            p.add_argument("--choose", choices=list(local_model.BY_ID), help="try this one instead")
            what = p.add_mutually_exclusive_group()
            what.add_argument("--show", action="store_true", help="say what suits this computer, change nothing")
            what.add_argument("--test", action="store_true", help="put every made-up request to the running model")
            what.add_argument("--off", action="store_true", help="go back to fixed phrases and Home Assistant")
        if name == "update":
            which = p.add_mutually_exclusive_group()
            which.add_argument("--check", action="store_true", help="say whether there is a newer version, change nothing")
            which.add_argument("--to", metavar="VERSION", help="this version, such as v0.9.0, instead of the newest; also to go back")
            which.add_argument("--finish", action="store_true", help=argparse.SUPPRESS)
        if name in ("install", "uninstall"):
            p.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
        if name == "install":
            p.add_argument("--start", action="store_true", help="enable and restart the services too")
            p.add_argument("--replace", action="store_true", help="replace files this installer did not write (a copy is kept)")
    a = ap.parse_args()
    if os.geteuid() == 0:
        raise Problem("run this as yourself, not as root")
    if a.cmd not in ("install", "uninstall", "models", "model", "venvs", "find-echo", "update") or any(getattr(a, x, False) for x in ("dry_run", "show", "test", "check")):
        a.func(a)
        return
    try:
        with one_at_a_time():
            a.func(a)
    except Busy as e:
        if a.cmd != "find-echo":
            raise
        print(e)                    # the timer comes back in two minutes


def guarded():
    """-> the exit status. What goes wrong is one readable message, not a traceback."""
    try:
        main()
        return 0
    except (Problem, updates.UpdateError) as e:
        print(f"echo_setup: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\necho_setup: stopped. Nothing is lost: run the same command again to go on", file=sys.stderr)
        return 130
    except OSError as e:
        print(f"echo_setup: {e.filename + ': ' if e.filename else ''}{e.strerror or e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(guarded())
