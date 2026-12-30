#!/usr/bin/env python3
"""Claude Code bridge API — exposes session management over HTTP for the Echo Show dashboard."""

import asyncio
import fcntl
import json
import os
import struct
import subprocess
import time
from urllib.parse import urlsplit
from aiohttp import web

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
AGENTS_TIMEOUT_S = 10       # `claude agents` that takes longer is stopped
WHISPER_HOST = os.environ.get("WHISPER_HOST", "127.0.0.1")
WHISPER_PORT = int(os.environ.get("WHISPER_PORT", "10300"))
# Text to speech: the Kokoro Wyoming server (tts-lab-wyoming, voice af_heart). The old
# PIPER_HOST/PIPER_PORT names are still read as a fallback; Piper itself was removed 2026-11-20.
TTS_HOST = os.environ.get("TTS_HOST") or os.environ.get("PIPER_HOST") or "127.0.0.1"
TTS_PORT = int(os.environ.get("TTS_PORT") or os.environ.get("PIPER_PORT") or "10201")
# LAN hardening: listen on loopback only (nginx-proxy on 8443 and the HA
# container are both on the host network), and only the dashboard origins may call it
# from a browser. Requests without an Origin header (curl, ask_claude.py) are allowed.
BRIDGE_HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
ALLOWED_ORIGINS = frozenset(
    o.strip() for o in os.environ.get(
        "BRIDGE_ALLOWED_ORIGINS",
        "https://192.0.2.20:8443,http://192.0.2.20:8123",
    ).split(",") if o.strip()
)
# POST routes that take JSON must say so, so a cross-site "simple" request
# (text/plain, form) cannot reach them without a CORS preflight.
JSON_POST_PATHS = frozenset({"/api/command", "/api/tts", "/api/voice_tap", "/api/kitchen_cmd", "/api/notes_done"})
# /api/command with {"voice": true} (the Echo listener): model and style for spoken answers.
# BRIDGE_VOICE_MODEL="" keeps the default model for voice too.
VOICE_MODEL = os.environ.get("BRIDGE_VOICE_MODEL", "haiku").strip()
# Voice latency: haiku spends 1-2.7 s thinking before a one-line spoken answer; "--effort low" cut "Why is the sky
# blue?" from 4.0 s to 1.5-2.0 s. BRIDGE_VOICE_EFFORT="" keeps the default effort. Answers are read at Claude's "result" message.
VOICE_EFFORT = os.environ.get("BRIDGE_VOICE_EFFORT", "low").strip()
VOICE_SYSTEM_PROMPT = os.environ.get(
    "BRIDGE_VOICE_PROMPT",
    "You are answering a spoken question on a kitchen smart speaker. Reply in plain spoken "
    "English, one to three short sentences, no markdown, no lists, no code.")

routes = web.RouteTableDef()


SESSIONS_ON = os.environ.get("BRIDGE_SESSIONS", "on").lower() not in ("off", "0", "false", "no")   # names and states of your Claude Code sessions


async def claude_sessions():
    """`claude agents --json` -> its list, None when it fails. One that does not answer is stopped, not left running."""
    try:
        proc = await asyncio.create_subprocess_exec(CLAUDE_BIN, "agents", "--json", stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), AGENTS_TIMEOUT_S)
        found = json.loads(out)
    except (asyncio.TimeoutError, ValueError):
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return found if isinstance(found, list) else None


@routes.get("/api/sessions")
async def list_sessions(request):
    if not SESSIONS_ON:
        return web.json_response([])
    # names and states only: no folders, ids or anything else about a session
    keep = ("name", "status", "startedAt")
    return web.json_response([{k: s[k] for k in keep if k in s} for s in await claude_sessions() or [] if isinstance(s, dict)])


@routes.get("/api/logs/{name}")
async def get_logs(request):
    """Off: session transcripts can hold private notes."""
    return web.json_response({"error": "The session view is turned off."}, status=403)


# ── Claude, locked down ──
# Everything on this bridge that asks Claude something goes through ask_claude_locked(): no tools, no MCP servers, no CLAUDE.md, no
# memory, no settings, hooks or plugins, no saved session, started in an empty folder. Claude Code reports its tools and folder in its
# first message, before the model runs; if that report is missing or shows anything else, the call is stopped and an error is returned.
# There is no fallback and no switch that turns this off.
# One more door: Claude Code itself pastes in the file behind an "@/path" in a question, with no tool involved. Three locks on it: every
# "@" is swapped for a look-alike before Claude sees it, attachments are switched off, and reading is denied in the settings given here.
LOCKED_ARGS = ("--safe-mode", "--setting-sources", "", "--strict-mcp-config", "--tools", "", "--disable-slash-commands",
               "--no-session-persistence", "--settings", '{"permissions":{"deny":["Read","Glob","Grep","Bash"]}}',
               "--output-format", "stream-json", "--verbose")
LOCKED_DIR = os.path.expanduser(os.environ.get("BRIDGE_EMPTY_DIR", "~/.local/share/claude-bridge/empty"))
MAX_PROMPT = 8000
CHAT_SYSTEM = ("You are answering on a small kitchen screen. Answer in plain text, briefly. You have no tools here and cannot see files, notes, "
               "sessions or the web; if asked for those, say so in one sentence.")


def _locked_dir():
    """The empty folder Claude starts in. Raises if it is a link, or if anything is in it."""
    os.makedirs(LOCKED_DIR, mode=0o700, exist_ok=True)
    if os.path.islink(LOCKED_DIR) or os.listdir(LOCKED_DIR):
        raise RuntimeError("the empty folder is not empty")
    return os.path.realpath(LOCKED_DIR)


def _locked_ok(init, folder, schema):
    """True when Claude's own first message shows no tools (StructuredOutput only formats the answer), no servers, no memory and the
    right folder."""
    return (init.get("tools") in ([], ["StructuredOutput"] if schema else []) and init.get("mcp_servers") == []
            and not init.get("memory_paths") and init.get("cwd") == folder)


async def ask_claude_locked(prompt, system, model="", effort="", schema=None, timeout=120):
    """-> (the "result" message, "") or (None, a short reason)."""
    try:
        folder = _locked_dir()
    except (OSError, RuntimeError) as e:
        return None, f"locked-down start refused: {e}"
    cmd = [CLAUDE_BIN, "-p", *LOCKED_ARGS, "--append-system-prompt", system]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if schema is not None:
        cmd += ["--json-schema", json.dumps(schema)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC", "MCP"))}
    env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_DISABLE_ATTACHMENTS="1")
    prompt = "Question: " + prompt.replace("@", "\uff20")      # the first words are fixed, so "/..." and "!..." are never commands
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=folder, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024)
    except OSError as e:
        return None, f"claude did not start ({type(e).__name__})"

    async def read():
        # the prompt goes in on stdin, so words that look like options stay words
        try:
            proc.stdin.write(prompt.encode("utf-8", "replace"))
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        checked = False
        while True:
            line = await proc.stdout.readline()
            if not line:
                return None, "no answer from claude"
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "system" and d.get("subtype") == "init":
                if not _locked_ok(d, folder, schema is not None):
                    return None, "claude did not start locked down"
                checked = True
            elif d.get("type") in ("assistant", "result", "user") and not checked:
                return None, "claude did not report how it started"
            elif d.get("type") == "result":
                return (None, "claude error") if d.get("is_error") else (d, "")

    done = False
    try:
        d, err = await asyncio.wait_for(read(), timeout)
        done = d is not None
        if err:
            print(f"claude call stopped: {err}", flush=True)
        return d, err
    except asyncio.TimeoutError:
        return None, "timeout"
    finally:
        async def reap():
            try:
                if not done:
                    proc.kill()
                await asyncio.wait_for(proc.stdout.read(), 10)    # drain, so it never blocks on a full pipe
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        asyncio.ensure_future(reap())   # the answer does not wait for the exit; never a zombie


@routes.post("/api/command")
async def run_command(request):
    """{"prompt", "voice"?} -> {"result"}. The Echo's Claude page, Home Assistant's "ask Claude" and the listener's spoken questions."""
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "bad json"}, status=400)
    prompt = body.get("prompt") if isinstance(body, dict) else None
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt:
        return web.json_response({"error": "empty prompt"}, status=400)
    if os.environ.get("BRIDGE_CLAUDE", "on").lower() in ("off", "0", "false", "no"):
        return web.json_response({"error": "Claude is switched off in the settings."}, status=503)
    if len(prompt) > MAX_PROMPT:
        return web.json_response({"error": "prompt too long"}, status=413)
    if body.get("voice") is True:      # spoken: a fast model and a short plain answer
        d, err = await ask_claude_locked(prompt, VOICE_SYSTEM_PROMPT, VOICE_MODEL, VOICE_EFFORT)
    else:
        d, err = await ask_claude_locked(prompt, CHAT_SYSTEM)
    if d is None or not isinstance(d.get("result"), str):
        return web.json_response({"error": err or "no answer from claude"}, status=502)
    return web.json_response({"result": d["result"]})


@routes.post("/api/stt")
async def speech_to_text(request):
    """Accept raw audio (WAV/PCM 16kHz 16bit mono), forward to Whisper via Wyoming protocol."""
    audio_data = await request.read()
    if len(audio_data) < 100:
        return web.json_response({"error": "no audio data"}, status=400)

    try:
        text = await wyoming_transcribe(audio_data)
        return web.json_response({"text": text})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@routes.post("/api/tts")
async def text_to_speech(request):
    """Accept text, synthesize via the Wyoming TTS (Kokoro af_heart), return WAV audio."""
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return web.json_response({"error": "empty text"}, status=400)

    try:
        wav_data = await wyoming_synthesize(text)
        return web.Response(body=wav_data, content_type="audio/wav")
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@routes.get("/api/health")
async def health(request):
    return web.json_response({"status": "ok"})


# ── Voice state (echo-listener -> dashboards) ──
# The listener POSTs to a second port bound to 127.0.0.1 only (VOICE_POST_PORT), so
# nothing on the LAN (nginx proxies only 5100) can set it. Pages read it with
# GET /api/voice_state?since=<seq>&wait=<s>, a long poll that answers as soon as
# the state changes (or after `wait` seconds).
VOICE_POST_PORT = int(os.environ.get("VOICE_POST_PORT", "5101"))
VOICE_STATES = ("idle", "wake", "listening", "thinking", "speaking", "error")
VOICE_ALIVE_S = 45      # listener heartbeats every 15 s
VOICE_STALE_S = 200     # a non-idle state this old is treated as idle (listener died)
_voice = {"state": "idle", "text": "", "hint": "", "level": 0.0, "seq": 0, "ts": 0.0, "beat": 0.0}
_voice_changed = None


try:
    import attention as _attention_mod
except ImportError:
    _attention_mod = None
ATTENTION_EVERY_S = 6
_attn = {}      # session name -> 'ask' | 'question' | 'approval' for sessions waiting on a human


async def _attention_loop():
    """Every few seconds, note which Claude sessions are waiting for a human answer, and wake
    the dashboards' long poll when that set changes. Only names and reasons leave this loop."""
    global _voice_changed, _attn
    if _attention_mod is None or not SESSIONS_ON:
        return
    loop = asyncio.get_running_loop()
    while True:
        try:
            sessions = await claude_sessions()
            found = _attn if sessions is None else await loop.run_in_executor(None, _attention_mod.scan, sessions)
            if found != _attn:
                _attn = found
                if _voice_changed is not None:
                    _voice_changed.set()
                _voice_changed = asyncio.Event()
        except Exception:
            pass
        await asyncio.sleep(ATTENTION_EVERY_S)


# ── Now playing (Spotify on the Echo -> the home dashboard's bottom bar) ──
# now_playing.py (next to this file) polls the Spotify Web API (adb dumpsys as a fallback)
# every 5 s while playing, 20 s otherwise, and keeps the current track's art as a 100 px JPEG.
# GET /api/now_playing?since=<seq>&wait=<s> is a long poll like /api/voice_state.
try:
    import now_playing as _np_mod
    _np = _np_mod.NowPlaying()
except Exception:
    _np_mod = _np = None
_np_changed = None


async def _now_playing_loop():
    global _np_changed
    if _np is None:
        return
    loop = asyncio.get_running_loop()
    while True:
        try:
            changed = await asyncio.wait_for(loop.run_in_executor(None, _np.poll_once), 30)
            if changed:
                if _np_changed is not None:
                    _np_changed.set()
                _np_changed = asyncio.Event()
        except Exception:
            pass
        await asyncio.sleep(_np.interval())


@routes.get("/api/now_playing")
async def get_now_playing(request):
    global _np_changed
    if _np is None:
        return web.json_response({"state": "idle", "seq": 0, "error": "unavailable"})
    try:
        since = int(request.query.get("since", "-1"))
        wait = min(max(float(request.query.get("wait", "0")), 0.0), 25.0)
    except ValueError:
        since, wait = -1, 0.0
    if wait and since == _np.seq:
        if _np_changed is None:
            _np_changed = asyncio.Event()
        try:
            await asyncio.wait_for(_np_changed.wait(), wait)
        except asyncio.TimeoutError:
            pass
    resp = web.json_response(_np.public())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@routes.get("/api/now_playing/art")
async def get_now_playing_art(request):
    if _np is None or not _np.art_key or request.query.get("v") != _np.art_key:
        return web.Response(status=404)
    return web.Response(body=_np.art_bytes, content_type="image/jpeg",
                        headers={"Cache-Control": "max-age=86400"})


def _voice_view():
    now = time.time()
    v = {k: _voice[k] for k in ("state", "text", "hint", "level", "seq", "ts")}
    v["attention"] = sorted(_attn)
    v["alive"] = now - _voice["beat"] < VOICE_ALIVE_S
    v["tap"] = now - _tap["polled"] < TAP_POLL_ALIVE_S    # the listener is reading taps: show the Talk button
    if v["state"] != "idle" and now - _voice["ts"] > VOICE_STALE_S:
        v.update(state="idle", text="", hint="", level=0.0)
    v["now"] = now
    return v


@routes.get("/api/voice_state")
async def get_voice_state(request):
    global _voice_changed
    try:
        since = int(request.query.get("since", "-1"))
        wait = min(max(float(request.query.get("wait", "0")), 0.0), 25.0)
    except ValueError:
        since, wait = -1, 0.0
    if wait and since == _voice["seq"]:
        if _voice_changed is None:
            _voice_changed = asyncio.Event()
        try:
            await asyncio.wait_for(_voice_changed.wait(), wait)
        except asyncio.TimeoutError:
            pass
    resp = web.json_response(_voice_view())
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def post_voice_state(request):
    global _voice_changed
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return web.json_response({"error": "bad json"}, status=400)
    now = time.time()
    _voice["beat"] = now
    if body.get("heartbeat") and set(body) <= {"heartbeat", "state"} and body.get("state") == _voice["state"]:
        return web.json_response({"ok": True, "seq": _voice["seq"]})   # liveness only, no change
    state = body.get("state", _voice["state"])
    if state not in VOICE_STATES:
        return web.json_response({"error": "bad state"}, status=400)
    if state != _voice["state"]:
        _voice["level"] = 0.0
        if "text" not in body and state in ("idle", "wake"):
            _voice["text"] = ""
        if "hint" not in body:
            _voice["hint"] = ""
    _voice["state"] = state
    if "text" in body:
        _voice["text"] = str(body["text"] or "")[:300]
    if "hint" in body:
        _voice["hint"] = str(body["hint"] or "")[:120]
    if "level" in body:
        try:
            _voice["level"] = min(max(float(body["level"]), 0.0), 1.0)
        except (TypeError, ValueError):
            pass
    _voice["seq"] += 1
    _voice["ts"] = now
    if _voice_changed is not None:
        _voice_changed.set()
    _voice_changed = asyncio.Event()
    return web.json_response({"ok": True, "seq": _voice["seq"]})


# ── Tap to talk (dashboard "Talk" button -> echo-listener), 2026-11-25 ──
# The wake word cannot be heard over loud music, so a tap on the home dashboard starts listening.
# POST /api/voice_tap (port 5100: reached from the LAN only through nginx /bridge/, host + Echo
# allowlist; JSON content type required, so a cross-site form cannot send it) only counts a tap.
# The listener reads the count with GET /api/voice_tap?since=<seq>&wait=<s> on the 127.0.0.1-only
# port (VOICE_POST_PORT), a long poll like /api/voice_state. Nothing in the body is used.
TAP_MIN_GAP_S = 1.0         # taps closer together than this count once (double taps)
TAP_POLL_ALIVE_S = 60       # the listener polls every <= 20 s
_tap = {"seq": 0, "ts": 0.0, "boot": round(time.time(), 3), "polled": 0.0}
_tap_changed = None


@routes.post("/api/voice_tap")
async def post_voice_tap(request):
    global _tap_changed
    now = time.time()
    listening = now - _tap["polled"] < TAP_POLL_ALIVE_S
    if now - _tap["ts"] < TAP_MIN_GAP_S:
        return web.json_response({"ok": True, "seq": _tap["seq"], "dup": True, "listener": listening})
    _tap["seq"] += 1
    _tap["ts"] = now
    if _tap_changed is not None:
        _tap_changed.set()
    _tap_changed = asyncio.Event()
    return web.json_response({"ok": True, "seq": _tap["seq"], "listener": listening})


async def get_voice_tap(request):
    """Local port only (registered in _serve): the listener's long poll of the tap count."""
    global _tap_changed
    try:
        since = int(request.query.get("since", "-1"))
        wait = min(max(float(request.query.get("wait", "0")), 0.0), 25.0)
    except ValueError:
        since, wait = -1, 0.0
    _tap["polled"] = time.time()
    if wait and since == _tap["seq"]:
        if _tap_changed is None:
            _tap_changed = asyncio.Event()
        try:
            await asyncio.wait_for(_tap_changed.wait(), wait)
        except asyncio.TimeoutError:
            pass
    now = time.time()
    _tap["polled"] = now
    return web.json_response({"seq": _tap["seq"], "ts": _tap["ts"], "boot": _tap["boot"], "now": now})


# ── Kitchen: cooking mode (echo-listener cooking.py -> www/cooking.html), 2026-11-25 ──
# The listener POSTs the cooking page's state (current step, scaled ingredients, named timers with
# absolute end times) to /api/kitchen on the 127.0.0.1-only port (VOICE_POST_PORT). Pages read it with
# GET /api/kitchen?since=<seq>&wait=<s> on 5100 (nginx /bridge/), a long poll like /api/voice_state;
# "now" lets the page correct for the Echo's clock when it draws the countdowns.
# The page's touch bar POSTs /api/kitchen_cmd {"cmd": "next"} (JSON only; only the words in KITCHEN_CMDS;
# nothing else in the body is used); the listener long-polls GET /api/kitchen_cmd on the local port.
# POST /api/recipe is on the local port ONLY (it runs claude -p, which costs money): a recipe as JSON
# (claude -p --json-schema, no tools, no MCP, validated here, asked once more if unusable), or an answer
# to a cooking question with the recipe as context. Model: BRIDGE_RECIPE_MODEL (sonnet), questions
# BRIDGE_RECIPE_ASK_MODEL (haiku). At most RECIPE_PER_HOUR calls an hour, one at a time.
KITCHEN_MAX_BYTES = 64 * 1024
KITCHEN_ALIVE_S = 75            # the listener posts at least every 30 s while it runs
KITCHEN_CMDS = frozenset({"next", "back", "repeat", "ingredients", "ack", "start"})
KCMD_MIN_GAP_S = 0.6            # the same button twice this fast counts once
_kitchen = {"seq": 0, "state": {"on": False}, "ts": 0.0, "beat": 0.0}
_kitchen_changed = None
_kcmd = {"seq": 0, "boot": round(time.time(), 3), "items": [], "polled": 0.0, "last": ("", 0.0)}
_kcmd_changed = None


@routes.get("/api/kitchen")
async def get_kitchen(request):
    global _kitchen_changed
    try:
        since = int(request.query.get("since", "-1"))
        wait = min(max(float(request.query.get("wait", "0")), 0.0), 25.0)
    except ValueError:
        since, wait = -1, 0.0
    if wait and since == _kitchen["seq"]:
        if _kitchen_changed is None:
            _kitchen_changed = asyncio.Event()
        try:
            await asyncio.wait_for(_kitchen_changed.wait(), wait)
        except asyncio.TimeoutError:
            pass
    now = time.time()
    resp = web.json_response({"seq": _kitchen["seq"], "state": _kitchen["state"], "now": now,
                              "alive": now - _kitchen["beat"] < KITCHEN_ALIVE_S,
                              "buttons": now - _kcmd["polled"] < TAP_POLL_ALIVE_S})
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def post_kitchen(request):
    """Local port only (registered in _serve): the listener's cooking state, or {"heartbeat": true}."""
    global _kitchen_changed
    raw = await request.read()
    if len(raw) > KITCHEN_MAX_BYTES:
        return web.json_response({"error": "too big"}, status=413)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "bad json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad json"}, status=400)
    _kitchen["beat"] = time.time()
    st = body.get("state")
    if isinstance(st, dict) and st != _kitchen["state"]:
        _kitchen["state"] = st
        _kitchen["seq"] += 1
        _kitchen["ts"] = time.time()
        if _kitchen_changed is not None:
            _kitchen_changed.set()
        _kitchen_changed = asyncio.Event()
    return web.json_response({"ok": True, "seq": _kitchen["seq"]})


@routes.post("/api/kitchen_cmd")
async def post_kitchen_cmd(request):
    global _kcmd_changed
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "bad json"}, status=400)
    cmd = body.get("cmd") if isinstance(body, dict) else None
    if cmd not in KITCHEN_CMDS:
        return web.json_response({"error": "unknown cmd"}, status=400)
    now = time.time()
    listening = now - _kcmd["polled"] < TAP_POLL_ALIVE_S
    if _kcmd["last"][0] == cmd and now - _kcmd["last"][1] < KCMD_MIN_GAP_S:
        return web.json_response({"ok": True, "seq": _kcmd["seq"], "dup": True, "listener": listening})
    _kcmd["last"] = (cmd, now)
    _kcmd["seq"] += 1
    _kcmd["items"] = (_kcmd["items"] + [{"seq": _kcmd["seq"], "cmd": cmd, "ts": now}])[-16:]
    if _kcmd_changed is not None:
        _kcmd_changed.set()
    _kcmd_changed = asyncio.Event()
    return web.json_response({"ok": True, "seq": _kcmd["seq"], "listener": listening})


async def get_kitchen_cmd(request):
    """Local port only: the listener's long poll of the touch-bar commands after `since`."""
    global _kcmd_changed
    try:
        since = int(request.query.get("since", "-1"))
        wait = min(max(float(request.query.get("wait", "0")), 0.0), 25.0)
    except ValueError:
        since, wait = -1, 0.0
    _kcmd["polled"] = time.time()
    if wait and since == _kcmd["seq"]:
        if _kcmd_changed is None:
            _kcmd_changed = asyncio.Event()
        try:
            await asyncio.wait_for(_kcmd_changed.wait(), wait)
        except asyncio.TimeoutError:
            pass
    now = time.time()
    _kcmd["polled"] = now
    return web.json_response({"seq": _kcmd["seq"], "boot": _kcmd["boot"], "now": now,
                              "cmds": [c for c in _kcmd["items"] if c["seq"] > since]})


RECIPE_MODEL = os.environ.get("BRIDGE_RECIPE_MODEL", "sonnet").strip()
RECIPE_ASK_MODEL = os.environ.get("BRIDGE_RECIPE_ASK_MODEL", "haiku").strip()
RECIPE_EFFORT = os.environ.get("BRIDGE_RECIPE_EFFORT", "low").strip()
RECIPE_DEADLINE_S = 45.0        # both attempts together
RECIPE_RETRY_MIN_S = 15.0       # a second attempt only if this much time is left
RECIPE_PER_HOUR = int(os.environ.get("BRIDGE_RECIPE_PER_HOUR", "30"))
RECIPE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "servings", "total_minutes", "ingredients", "steps"],
    "properties": {
        "title": {"type": "string"}, "servings": {"type": "integer"}, "total_minutes": {"type": "integer"},
        "ingredients": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["qty", "unit", "item"],
            "properties": {"qty": {"type": ["number", "null"]}, "unit": {"type": "string"},
                           "item": {"type": "string"}, "note": {"type": "string"}}}},
        "steps": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["text"],
            "properties": {"text": {"type": "string"}, "timer_seconds": {"type": "integer"},
                           "timer_name": {"type": "string"}}}}}}
RECIPE_PROMPT = (
    "You write home recipes for a kitchen display that reads one step at a time aloud. Each step is one or "
    "two short spoken sentences, at most 200 characters. Never put amounts or quantities in step text; refer "
    "to ingredients by name ('add the soy sauce mixture'). Put any wait or cook time in timer_seconds with a "
    "two-word timer_name. Include safe internal temperatures for meat. Use US units. Between 3 and 20 steps "
    "and at most 30 ingredients. qty is a number (decimals, not fractions) or null for 'to taste'.")
ASK_PROMPT = (
    "You answer a cook's question at the stove, spoken aloud by a kitchen smart speaker. Reply in plain spoken "
    "English, one to three short sentences, no markdown, no lists. For a substitution, give the swap and how "
    "much to use for this recipe. Use US units. Be food safe.")
_recipe_lock = None
_recipe_calls = []


def _recipe_check(r):
    """'' if the recipe is usable, else why. The listener's cooking.validate() has the same limits."""
    if not isinstance(r, dict):
        return "not an object"
    if not 1 <= len(str(r.get("title") or "").strip()) <= 80:
        return "title"
    if not isinstance(r.get("servings"), int) or not 1 <= r["servings"] <= 24:
        return "servings"
    ings, steps = r.get("ingredients"), r.get("steps")
    if not isinstance(ings, list) or not 1 <= len(ings) <= 40:
        return "ingredient count"
    if not isinstance(steps, list) or not 1 <= len(steps) <= 30:
        return "step count"
    for i in ings:
        if not isinstance(i, dict) or not str(i.get("item") or "").strip():
            return "ingredient"
        if i.get("qty") is not None and not isinstance(i["qty"], (int, float)):
            return "ingredient qty"
    for s in steps:
        if not isinstance(s, dict) or not 5 <= len(" ".join(str(s.get("text") or "").split())) <= 260:
            return "step text"
        ts = s.get("timer_seconds")
        if ts not in (None, 0) and (not isinstance(ts, int) or not 10 <= ts <= 6 * 3600):
            return "timer"
    return ""


async def _claude_json(prompt, system, model, schema, timeout):
    """One locked-down Claude call. -> (structured output or result text, error)."""
    d, err = await ask_claude_locked(prompt, system, model, RECIPE_EFFORT, schema, timeout)
    if d is None:
        return None, err
    if schema is None:
        r = d.get("result")
        return (r, "") if isinstance(r, str) and r.strip() else (None, "empty answer")
    so = d.get("structured_output")
    if so is None:
        try:
            so = json.loads(d.get("result") or "")
        except ValueError:
            so = None
    return (so, "") if so is not None else (None, "no structured output")


async def post_recipe(request):
    """Local port only. {"dish", "servings", "notes"?, "rescale"?: recipe} -> {"recipe"}; or
    {"question", "context"?: {"title","servings","step","ingredients"}} -> {"answer"}."""
    global _recipe_lock
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return web.json_response({"error": "bad json"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad json"}, status=400)
    now = time.time()
    _recipe_calls[:] = [t for t in _recipe_calls if now - t < 3600]
    if len(_recipe_calls) >= RECIPE_PER_HOUR:
        return web.json_response({"error": "too many recipe calls this hour"}, status=429)
    if _recipe_lock is None:
        _recipe_lock = asyncio.Lock()
    if _recipe_lock.locked():
        return web.json_response({"error": "busy"}, status=429)
    async with _recipe_lock:
        t0 = time.monotonic()
        if body.get("question"):
            q = " ".join(str(body["question"]).split())[:300]
            c = body.get("context") if isinstance(body.get("context"), dict) else {}
            prompt = f"Question: {q}"
            if c.get("title"):
                ings = "; ".join(str(x)[:80] for x in (c.get("ingredients") or [])[:40])
                prompt += (f"\nThe cook is making {str(c['title'])[:80]} for {str(c.get('servings'))[:3]} servings."
                           + (f"\nCurrent step: {str(c.get('step'))[:260]}" if c.get("step") else "")
                           + (f"\nIngredients: {ings}" if ings else ""))
            _recipe_calls.append(now)
            ans, err = await _claude_json(prompt, ASK_PROMPT, RECIPE_ASK_MODEL, None, 30)
            if ans is None:
                return web.json_response({"error": err}, status=502)
            return web.json_response({"answer": " ".join(ans.split())[:600],
                                      "secs": round(time.monotonic() - t0, 1)})
        dish = " ".join(str(body.get("dish") or "").split())[:80]
        if not dish:
            return web.json_response({"error": "no dish"}, status=400)
        try:
            servings = min(max(int(body.get("servings") or 2), 1), 24)
        except (TypeError, ValueError):
            servings = 2
        notes = " ".join(str(body.get("notes") or "").split())[:200]
        prompt = f"Recipe for: {dish}, {servings} servings." + (f" Notes: {notes}" if notes else "")
        base = body.get("rescale")
        if isinstance(base, dict) and not _recipe_check(base):
            prompt = (f"Rewrite this recipe for {servings} servings. Keep the same dish and steps; change the "
                      f"amounts, and cook times only where the larger or smaller batch needs it. Recipe: "
                      + json.dumps(base)[:20000])
        why = ""
        for attempt in (1, 2):
            left = RECIPE_DEADLINE_S - (time.monotonic() - t0)
            if attempt == 2 and left < RECIPE_RETRY_MIN_S:
                break
            _recipe_calls.append(time.time())
            r, err = await _claude_json(prompt, RECIPE_PROMPT, RECIPE_MODEL, RECIPE_SCHEMA, left)
            why = err or _recipe_check(r)
            if not why:
                return web.json_response({"recipe": r, "attempts": attempt, "model": RECIPE_MODEL,
                                          "secs": round(time.monotonic() - t0, 1)})
            print(f"recipe attempt {attempt} unusable: {why}", flush=True)
            if err == "timeout":
                break
        return web.json_response({"error": f"no usable recipe ({why})"}, status=502)


# ── Wyoming protocol helpers ──

async def wyoming_transcribe(audio_bytes: bytes) -> str:
    reader, writer = await asyncio.open_connection(WHISPER_HOST, WHISPER_PORT)
    try:
        rate = 16000
        width = 2
        channels = 1

        # Strip WAV header if present
        pcm = audio_bytes
        if audio_bytes[:4] == b"RIFF":
            pcm = audio_bytes[44:]

        # Send audio-start
        await _wy_send(writer, "audio-start", {
            "rate": rate, "width": width, "channels": channels,
            "timestamp": 0
        })

        # Send audio chunks
        chunk_size = 4096
        for i in range(0, len(pcm), chunk_size):
            chunk = pcm[i:i + chunk_size]
            await _wy_send(writer, "audio-chunk", {
                "rate": rate, "width": width, "channels": channels,
                "timestamp": i // (rate * width * channels)
            }, payload=chunk)

        # Send audio-stop
        await _wy_send(writer, "audio-stop", {"timestamp": 0})

        # Read response
        while True:
            evt_type, evt_data, _ = await asyncio.wait_for(
                _wy_recv(reader), timeout=30
            )
            if evt_type == "transcript":
                return evt_data.get("text", "")
            if evt_type == "error":
                raise RuntimeError(evt_data.get("text", "transcription failed"))
    finally:
        writer.close()
        await writer.wait_closed()


async def wyoming_synthesize(text: str) -> bytes:
    reader, writer = await asyncio.open_connection(TTS_HOST, TTS_PORT)
    try:
        await _wy_send(writer, "synthesize", {"text": text})

        wav_header = None
        pcm_chunks = []
        rate = 22050
        width = 2
        channels = 1

        while True:
            evt_type, evt_data, payload = await asyncio.wait_for(
                _wy_recv(reader), timeout=30
            )
            if evt_type == "audio-start":
                rate = evt_data.get("rate", 22050)
                width = evt_data.get("width", 2)
                channels = evt_data.get("channels", 1)
            elif evt_type == "audio-chunk" and payload:
                pcm_chunks.append(payload)
            elif evt_type == "audio-stop":
                break
            elif evt_type == "error":
                raise RuntimeError(evt_data.get("text", "synthesis failed"))

        pcm = b"".join(pcm_chunks)
        return _make_wav(pcm, rate, width, channels)
    finally:
        writer.close()
        await writer.wait_closed()


async def _wy_send(writer, evt_type: str, data: dict, payload: bytes = None):
    header = json.dumps({
        "type": evt_type,
        "data": data,
        "payload_length": len(payload) if payload else 0,
    })
    writer.write(header.encode() + b"\n")
    if payload:
        writer.write(payload)
    await writer.drain()


async def _wy_recv(reader):
    line = await reader.readline()
    if not line:
        raise ConnectionError("connection closed")
    msg = json.loads(line)
    evt_type = msg.get("type", "")
    evt_data = msg.get("data") or {}
    data_len = msg.get("data_length", 0) or 0
    payload_len = msg.get("payload_length", 0) or 0
    if data_len > 0:
        extra = json.loads(await reader.readexactly(data_len))
        evt_data = {**evt_data, **extra}
    payload = None
    if payload_len > 0:
        payload = await reader.readexactly(payload_len)
    return evt_type, evt_data, payload


def _make_wav(pcm: bytes, rate: int, width: int, channels: int) -> bytes:
    data_len = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_len, b"WAVE",
        b"fmt ", 16, 1, channels,
        rate, rate * width * channels, width * channels, width * 8,
        b"data", data_len,
    )
    return header + pcm


# ── Household notes (echo-listener echo_notes.py -> dashboard.html), 2026-12-08 ──
# The listener adds notes to this file; the dashboard reads them and removes one when its Done button is
# tapped. Same lock file and atomic replace as echo_notes.py.
NOTES_FILE = os.environ.get("ECHO_NOTES_FILE", os.path.expanduser("~/.local/state/echo-notes.json"))


def _read_notes():
    try:
        with open(NOTES_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


@routes.get("/api/notes")
async def get_notes(request):
    try:
        notes = _read_notes()
    except (OSError, ValueError):
        return web.json_response({"error": "notes unreadable"}, status=500)
    resp = web.json_response({"notes": notes})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@routes.post("/api/notes_done")
async def post_notes_done(request):
    try:
        note_id = int((await request.json())["id"])
        os.makedirs(os.path.dirname(NOTES_FILE), exist_ok=True)
        with open(NOTES_FILE + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            notes = [n for n in _read_notes() if n.get("id") != note_id]
            with open(NOTES_FILE + ".tmp", "w") as f:
                json.dump(notes, f)
            os.replace(NOTES_FILE + ".tmp", NOTES_FILE)
    except (OSError, ValueError, KeyError, TypeError):
        return web.json_response({"error": "bad request"}, status=400)
    return web.json_response({"ok": True, "notes": notes})


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# nginx passes on the name that the dashboard was opened with, so those are the addresses of ALLOWED_ORIGINS.
ALLOWED_HOSTS = LOOPBACK_HOSTS | {h for h in (urlsplit(o).hostname for o in ALLOWED_ORIGINS) if h}


def _host_name(request):
    """The host the caller asked for, without the port. A website that points its own name at this computer (DNS
    rebinding) is same-origin for the browser and sends no Origin, but its name still stands here."""
    try:
        return urlsplit("//" + request.headers.get("Host", "")).hostname
    except ValueError:
        return None


@web.middleware
async def local_programs_only(request, handler):
    """For the port that only the listener uses. Its requests have no Origin; a browser adds one to every cross-site POST."""
    if "Origin" in request.headers or _host_name(request) not in LOOPBACK_HOSTS:
        return web.json_response({"error": "only for programs on this computer"}, status=403)
    return await handler(request)


def create_local_app():
    local = web.Application(middlewares=[local_programs_only])
    local.router.add_post("/api/voice_state", post_voice_state)
    local.router.add_get("/api/voice_tap", get_voice_tap)
    local.router.add_post("/api/kitchen", post_kitchen)          # cooking mode
    local.router.add_get("/api/kitchen_cmd", get_kitchen_cmd)
    local.router.add_post("/api/recipe", post_recipe)
    return local


def create_app():
    # CORS for dashboard
    @web.middleware
    async def cors_middleware(request, handler):
        if _host_name(request) not in ALLOWED_HOSTS:
            return web.json_response({"error": "host not allowed"}, status=403)
        origin = request.headers.get("Origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            return web.json_response({"error": "origin not allowed"}, status=403)
        if request.method == "OPTIONS":
            resp = web.Response()
        elif (request.method == "POST" and request.path in JSON_POST_PATHS
              and request.content_type != "application/json"):
            resp = web.json_response({"error": "Content-Type must be application/json"}, status=415)
        else:
            resp = await handler(request)
        if origin is not None:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Vary"] = "Origin"
        return resp
    app = web.Application(middlewares=[cors_middleware])
    app.add_routes(routes)
    return app


async def _serve(port=5100, voice_port=VOICE_POST_PORT):
    main = web.AppRunner(create_app())
    await main.setup()
    await web.TCPSite(main, BRIDGE_HOST, port).start()
    lr = web.AppRunner(create_local_app())
    await lr.setup()
    await web.TCPSite(lr, "127.0.0.1", voice_port).start()
    print(f"bridge on {BRIDGE_HOST}:{port}; voice_state POST on 127.0.0.1:{voice_port}", flush=True)
    asyncio.create_task(_attention_loop())
    asyncio.create_task(_now_playing_loop())
    await asyncio.Event().wait()


if __name__ == "__main__":
    import sys
    p = int(sys.argv[1]) if len(sys.argv) > 1 else 5100
    vp = int(sys.argv[2]) if len(sys.argv) > 2 else VOICE_POST_PORT
    asyncio.run(_serve(p, vp))
