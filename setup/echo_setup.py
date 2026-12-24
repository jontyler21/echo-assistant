#!/usr/bin/env python3
"""Set up the Echo assistant on this computer. Standard library only; never needs root. Python 3.11 or newer.

  echo_setup.py init                 write settings.toml and secrets.env to fill in
  echo_setup.py check [--quiet]      are the settings complete and right?
  echo_setup.py venvs                Python packages, pinned with checksums (uses uv)
  echo_setup.py models               download the speech and voice models and check them
  echo_setup.py install [--dry-run] [--start] [--replace]
                                     write the configuration, pages and services; --start also starts them
  echo_setup.py doctor               is everything running?
  echo_setup.py find-echo            follow the Echo to a new address (a timer runs this)
  echo_setup.py uninstall [--dry-run]    take away what install wrote; settings, models, notes and Home Assistant's data stay

install can be run again any time: it writes only what changed, never touches a file it did not write unless --replace is given (the old one is
kept as FILE.before-echo-assistant), and stops before writing anything when the settings are wrong."""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
import zoneinfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONF = Path(os.environ.get("ECHO_ASSISTANT_CONF") or "~/.config/echo-assistant").expanduser()
UNITS = Path(os.environ.get("ECHO_ASSISTANT_UNITS") or "~/.config/systemd/user").expanduser()
TEMPLATES = ROOT / "setup" / "templates"
TOPIC = "wallpanel/mywallpanel"
WHISPER = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
PAGES = ("dashboard.html", "claude-dashboard.html", "cooking.html", "art.html", "agenda.html", "voice-overlay.js")


class Problem(Exception):
    """Something to tell the user, without a traceback."""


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


SCHEMA = {
    "host": {"lan_ip": _ip, "timezone": _zone, "data_dir": _path},
    "echo": {"ip": _ip, "mac": _maybe(_mac), "usb_serial": _maybe(lambda v: None if re.fullmatch(r"[A-Za-z0-9]+", str(v)) else "must be letters and digits"), "volume_cap": _num(1, 15), "auto_dim": _flag},
    "home_assistant": {"run_container": _flag, "config_dir": _path, "weather_entity": _entity("weather"), "calendar_entity": _maybe(_entity("calendar")), "light_entity": _maybe(_entity("light")),
                       "notify_service": _maybe(_name), "climate": _climate},
    "assistant": {"spoken_ack": _text, "conversation": _flag, "followup_seconds": _num(3, 20), "spotify_device": _text, "keep_heard_text": _flag},
    "local_model": {"enabled": _flag, "port": _num(1024, 65535), "model": _maybe(lambda v: None if re.fullmatch(r"[^\s,\"'$`\\]+", str(v)) else "must be the server's model name")},
    "claude": {"enabled": _flag, "program": lambda v: None if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._/~-]+", v) else "must be a program name or path", "show_sessions": _flag},
    "search": {"searxng_url": _maybe(_url("https?"))},
    "tv": {"enabled": _flag, "remote_entity": _maybe(_entity("remote")), "player_entity": _maybe(_entity("media_player")), "name": _text, "ip": _maybe(_ip), "mac": _maybe(_mac), "youtube_handle": _text, "disney_profile": _label},
    "dog_camera": {"enabled": _flag, "device": _maybe(_name), "camera_entity": _maybe(_entity("camera")), "phone_wifi_sensor": _maybe(_entity("sensor")), "home_wifi": _maybe(_text), "bark_alerts": _flag},
    "phone_remote": {"enabled": _flag, "public_origin": _maybe(lambda v: None if re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d+)?", str(v)) else "must look like https://my-pc.example.ts.net:8443"), "allowed_users": _logins},
}
NEEDED_WHEN_ON = {"local_model": ("model",), "tv": ("remote_entity", "player_entity", "ip", "mac"), "dog_camera": ("device", "camera_entity"), "phone_remote": ("public_origin", "allowed_users")}


def load():
    """-> (settings, list of problems). Missing values come from the example file."""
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
    env = {
        "ECHO_ROOT": ROOT, "ECHO_DATA_DIR": data, "ECHO_ENV_FILE": CONF / "secrets.env", "ECHO_UID": os.getuid(), "ECHO_GID": os.getgid(), "ECHO_TIMEZONE": h["timezone"], "ECHO_TZ": h["timezone"], "ECHO_AGENDA_TZ": h["timezone"], "ECHO_WAKE_CONTAINER": "echo-assistant-openwakeword-1",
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
        "ECHO_LOCAL_ENDPOINTS": f"{lm['port']}:{lm['model'] or 'none'}", "ECHO_CLAUDE_DEADLINE_S": 15,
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


def units_wanted(cfg):
    out = ["echo-listener.service", "echo-bridge.service", "echo-tts.service", "echo-adb.service", "echo-health.service", "echo-health.timer"]
    out += ["echo-autodim.service"] * cfg["echo"]["auto_dim"] + ["echo-find.service", "echo-find.timer"] * bool(cfg["echo"]["mac"])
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
    names = env | {"ROOT": str(ROOT), "CONF": str(CONF), "DATA": str(data), "CLIMATE_ROWS": "".join(f"[\\'{c['entity']}\\',C]," for c in cfg["home_assistant"]["climate"])}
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
        raise Problem(f"{CONF / 'installed.json'} is damaged; it lists what was installed") from None


def write(path, content, mode):
    """Through a new file and one rename, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(*cmd, **kw):
    return subprocess.run([str(c) for c in cmd], text=True, capture_output=True, **kw)


def systemctl(*args):
    r = run("systemctl", "--user", *args)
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
        need = {"adb": "android-tools", "docker": "docker", "openssl": "openssl", "ffmpeg": "ffmpeg", "bwrap": "bubblewrap"}
        if cfg["claude"].get("enabled") is True:
            need[expand(str(cfg["claude"]["program"]))] = "Claude Code"
        bad += [f"the program {p} is missing (package {pkg})" for p, pkg in need.items() if not shutil.which(p)]
    return cfg, token, bad


def cmd_check(a):
    _cfg, _token, bad = checked(programs=not a.quiet)
    for b in bad:
        print("problem:", b, file=sys.stderr)
    if bad:
        raise SystemExit(2)
    if not a.quiet:
        print("The settings are complete.")


def cmd_install(a):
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
    if a.dry_run:
        print("Dry run: nothing was changed.")
        return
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
            run("systemctl", "--user", "disable", "--now", p.name)
        if digest(p.read_bytes()) == old[str(p)]:
            p.unlink()
        new.pop(str(p))
    for p, (content, _m) in wanted.items():
        new[str(p)] = digest(content)
    write(CONF / "installed.json", json.dumps(new, indent=1).encode(), 0o600)
    one_time(cfg, data)
    systemctl("daemon-reload")
    on = [u for u in units_wanted(cfg) if not (u.endswith(".service") and u.replace(".service", ".timer") in units_wanted(cfg))]
    print("\nWritten. What is left:")
    if not (www / "configuration.yaml").exists() or "packages" not in (www / "configuration.yaml").read_text(errors="replace"):
        print(f"- in {www / 'configuration.yaml'}, under homeassistant:, add   packages: !include_dir_named packages")
    profile = " --profile homeassistant" if cfg["home_assistant"]["run_container"] else ""
    print(f"- containers:  docker compose --env-file {CONF / 'echo.env'} -f {TEMPLATES / 'compose.yaml'}{profile} up -d")
    if a.start:
        systemctl("enable", *on)
        systemctl("restart", *on)           # in one call, so that systemd keeps the units' order
        print("- services: started")
        if any(data / "nginx" in p.parents for _w, p in todo):
            r = run("docker", "exec", "echo-assistant-nginx-1", "nginx", "-s", "reload")
            print("- pages: " + ("nginx reloaded" if r.returncode == 0 else "nginx is not running yet"))
    else:
        print(f"- services:    systemctl --user enable --now {' '.join(on)}")
    if any(p.name == "echo_assistant.yaml" for _w, p in todo):
        print("- Home Assistant: restart it if it is running (Settings, System, the power button)")
    print("- then:        python3 setup/echo_setup.py doctor")


HA_FIRST = """default_config:
homeassistant:
  packages: !include_dir_named packages
automation: !include automations.yaml
script: !include scripts.yaml
scene: !include scenes.yaml
"""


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
    if not pw.exists() or not line.exists():
        if not pw.exists():
            write(pw, secrets.token_urlsafe(24).encode() + b"\n", 0o600)
        write(line, mqtt_password_line(pw.read_text().strip()).encode(), 0o600)
        print(f"made     the Echo's MQTT password: {pw} (enter it in WallPanel, see docs/install.md)")
    tls = data / "nginx" / "tls"
    if not (tls / "cert.pem").exists():
        old = os.umask(0o077)
        try:
            r = run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-subj", "/CN=echo-assistant", "-keyout", tls / "key.pem", "-out", tls / "cert.pem")
        finally:
            os.umask(old)
        if r.returncode:
            raise Problem("openssl could not make the certificate: " + r.stderr.strip()[-200:])
        print("made     the certificate for the Echo's pages")


def cmd_uninstall(a):
    old = read_manifest()
    if not old:
        print("Nothing is installed.")
        return
    units = [Path(p).name for p in old if p.endswith((".service", ".timer"))]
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
    run("systemctl", "--user", "disable", "--now", *units)
    for p in map(Path, old):
        if p.exists() and p not in kept:
            p.unlink()
        before = p.with_name(p.name + ".before-echo-assistant")
        if before.exists() and not p.exists():
            os.replace(before, p)
            print(f"put back {p}")
    (CONF / "installed.json").unlink()
    run("systemctl", "--user", "daemon-reload")
    print(f"Done. Your settings ({CONF}), models, notes and Home Assistant's data are still there. Containers: docker compose -p echo-assistant down")


MODELS = [   # (folder under models/, file, sha256, bytes, address)
    ("tts/kokoro", "kokoro-v1.0.onnx", "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5", 325532387, "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"),
    ("tts/kokoro", "voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d", 28214398, "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"),
    ("yamnet", "yamnet.tflite", "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf", 4126810, "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"),
]
TAR = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/" + WHISPER + ".tar.bz2", "6fc4426b54aa549a0019b8a75b8dea59164e71790a37ac56a045ad57f915f714", 482440461)
SPEECH = {"encoder.int8.onnx": "92a10bd9c23936ea0566c29f963bc57c2a5df4261b6a8921c39abea66557ca8b", "decoder.int8.onnx": "4d097bae3bac5c96018d5293ba39f1b657296102b142affda40378f38b020f41",
          "joiner.int8.onnx": "77a29f3e5ac7d37074e0af465391b80f314015d5b97f0f90c6c7767f1d56f428", "tokens.txt": None}


def file_digest(p):
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def download(url, dest, want, size):
    """https only, into a .part file; only a file with the right checksum gets its name."""
    part = dest.with_name(dest.name + ".part")
    print(f"download {url} ({size / 1e6:.0f} MB)", flush=True)
    try:
        with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as f:
            if not r.url.startswith("https://"):
                raise Problem(f"{url} led to an address without https")
            shutil.copyfileobj(r, f, 1 << 20)
    except OSError as e:
        part.unlink(missing_ok=True)
        raise Problem(f"the download failed: {e}") from None
    got = file_digest(part)
    if got != want:
        part.unlink()
        raise Problem(f"{url} does not have the expected checksum, so it was not kept.\n  expected {want}\n  got      {got}")
    os.replace(part, dest)


def cmd_models(_a):
    cfg, _bad = load()
    root = Path(expand(cfg["host"]["data_dir"])) / "models"
    for folder, name, want, size, url in MODELS:
        p = root / folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and file_digest(p) == want:
            print(f"ok       {p}")
        else:
            download(url, p, want, size)
    speech = root / "whisper" / WHISPER
    if all((speech / n).exists() and (not d or file_digest(speech / n) == d) for n, d in SPEECH.items()):
        print(f"ok       {speech}")
        return
    speech.mkdir(parents=True, exist_ok=True)
    tar = root / "speech.tar.bz2"
    download(TAR[0], tar, TAR[1], TAR[2])
    with tarfile.open(tar) as t:                    # only the four files we know, by our own names
        for n, d in SPEECH.items():
            src = t.extractfile(f"{WHISPER}/{n}")
            if src is None:
                raise Problem(f"{n} is missing from the archive")
            with open(speech / (n + ".part"), "wb") as f:
                shutil.copyfileobj(src, f, 1 << 20)
            if d and file_digest(speech / (n + ".part")) != d:
                raise Problem(f"{n} in the archive does not have the expected checksum")
            os.replace(speech / (n + ".part"), speech / n)
    tar.unlink()
    print(f"ok       {speech}")


def cmd_venvs(_a):
    cfg, _bad = load()
    if not shutil.which("uv"):
        raise Problem("the program uv is missing (package uv, or https://docs.astral.sh/uv/)")
    root = Path(expand(cfg["host"]["data_dir"])) / "venvs"
    req = ROOT / "setup" / "requirements"
    want = {"main": req / "main.lock", "tts": req / "tts.lock"}
    if cfg["dog_camera"]["enabled"] and cfg["dog_camera"]["bark_alerts"]:
        want["bark"] = ROOT / "echo-listener" / "bark-requirements.lock"
    if cfg["tv"]["enabled"]:
        want["ocr"] = ROOT / "echo-listener" / "ocr-requirements.lock"
    for name, lock in want.items():
        print(f"packages {root / name}", flush=True)
        if not (root / name / "bin" / "python").exists():
            r = run("uv", "venv", "--quiet", "--python", "3.14", root / name)
            if r.returncode:
                raise Problem("uv venv: " + r.stderr.strip()[-400:])
        r = run("uv", "pip", "sync", "--quiet", "--python", root / name / "bin" / "python", "--require-hashes", "--only-binary", ":all:", lock)
        if r.returncode:
            raise Problem("uv pip sync: " + r.stderr.strip()[-400:])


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

    say("settings", not bad, "; ".join(bad))
    if bad:
        raise SystemExit(1)
    ip, adb = env["ECHO_IP"], ["adb", "-s", env["ECHO_SERIAL_WIFI"]]
    for u in units_wanted(cfg):
        if u.endswith(".timer") or u.replace(".service", ".timer") not in units_wanted(cfg):
            say(u, run("systemctl", "--user", "is-active", u).stdout.strip() == "active", f"journalctl --user -u {u} -n 30")
    for name, port in (("speech to text", 10300), ("wake word", 10400), ("voice", 10201), ("bridge", 5100), ("Home Assistant", 8123), ("MQTT", 1883), ("pages (nginx)", 8443)):
        say(f"{name} answers on port {port}", port_open("127.0.0.1", port))
    say("MQTT without a password stays on this computer", not port_open(env["ECHO_HOST_IP"], 1883), "port 1883 must not be open on the network")
    say("the Echo's MQTT port is open", port_open(env["ECHO_HOST_IP"], 1884))
    try:
        q = urllib.request.Request(env["ECHO_HA_URL"] + "/api/", headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(q, timeout=5) as r:
            good = r.status == 200
    except OSError:
        good = False
    say("Home Assistant accepts the token", good, "make a new one and put it in secrets.env")
    up = run(*adb, "get-state").stdout.strip() == "device"
    say(f"the Echo is connected at {ip}", up, "is it on, and is network adb enabled? See docs/troubleshooting.md")
    if up:
        rules = run(*adb, "shell", "{ iptables -S INPUT; ip6tables -S INPUT | sed s/^/6/; } | grep -E -- '--dport (2971|5555|4444|8554|8000|3702) .*DROP' | sort -u | wc -l").stdout.strip()
        say("the Echo's firewall rules are set", rules.isdigit() and int(rules) >= 12, "they come back within a minute of a restart")
        say("the microphone program is on the Echo", run(*adb, "shell", "test -x /data/local/tmp/echo-mic/spicap2").returncode == 0, "see docs/install.md")
    if cfg["local_model"]["enabled"]:
        say(f"the local model answers on port {cfg['local_model']['port']}", port_open("127.0.0.1", cfg["local_model"]["port"]))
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
    for name, f in (("init", cmd_init), ("check", cmd_check), ("venvs", cmd_venvs), ("models", cmd_models), ("install", cmd_install), ("doctor", cmd_doctor), ("find-echo", cmd_find_echo), ("uninstall", cmd_uninstall)):
        p = sub.add_parser(name)
        p.set_defaults(func=f)
        if name == "check":
            p.add_argument("--quiet", action="store_true", help="print problems only, and do not look for programs")
        if name in ("install", "uninstall"):
            p.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
        if name == "install":
            p.add_argument("--start", action="store_true", help="enable and restart the services too")
            p.add_argument("--replace", action="store_true", help="replace files this installer did not write (a copy is kept)")
    a = ap.parse_args()
    if os.geteuid() == 0:
        raise Problem("run this as yourself, not as root")
    a.func(a)


if __name__ == "__main__":
    try:
        main()
    except Problem as e:
        print(f"echo_setup: {e}", file=sys.stderr)
        raise SystemExit(2) from None
