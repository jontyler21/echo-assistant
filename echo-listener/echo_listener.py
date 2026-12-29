#!/usr/bin/env python3
"""Always-on voice listener for the Echo Show 5 (host side, stdlib only).

Mic audio comes from the Echo over `adb exec-out spicap` (16 kHz S16 mono).
Wake word: Wyoming openWakeWord (hey_jarvis, or the names in ECHO_WAKE_NAMES). Command: energy VAD -> Wyoming
Whisper. Routing: navigation and "Claude ..." are handled here; everything else
goes to Home Assistant's conversation agent (lights, timers, questions, HA's own
"claude {command}" intents). Every reply is spoken in the one Kokoro voice
(af_heart) via the bridge /api/tts, written to Home Assistant www and played by
WallPanel over MQTT "audio".

Home Assistant token: HA_TOKEN from the environment (systemd EnvironmentFile), or
read from ~/.config/echo-listener/env (mode 600) when it is not set. Never logged.

Privacy: audio lives only in memory (a short rolling pre-roll buffer and the
current command). Nothing is recorded to disk except the spoken reply WAV.
The log keeps one line with the recognised command text.

Stop it:  systemctl --user stop echo-listener
Modes:    --selftest | --once | --inject <wav>
"""
import argparse
import array
import asyncio
import collections
import difflib
import json
import math
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import wave

# The service runs with `python3 -I`, which does not put this folder on sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import media_duck   # pause the Echo's music while listening/replying (ECHO_DUCK=0 turns off)
import echo_memory  # keep background work off the app in front (ECHO_MEM=0 turns off)
import echo_timers  # listener-owned named timers + music sleep timer (HA refuses timers here); ECHO_TIMERS=off turns off
TIMERS = os.environ.get("ECHO_TIMERS", "on").lower() not in ("0", "off", "false", "no")
import echo_reminders   # spoken reminders (S8); ECHO_REMINDERS=off turns off
REMINDERS = os.environ.get("ECHO_REMINDERS", "on").lower() not in ("0", "off", "false", "no")
import echo_tv_hush   # pause the TV while a command is heard; ECHO_TV_HUSH=off turns off
import echo_live_audio   # mic audio for the phone's camera view; ECHO_LIVE_AUDIO=off turns off
import echo_bark   # dog-sound alerts while the owner's phone is away; ECHO_BARK=off turns off
import echo_notes   # household notes on the dashboard; ECHO_NOTES=off turns off
import echo_lookup   # 'what are the Morning Signals headlines', 'look up X': local search + local model; ECHO_LOOKUP=off turns off
from echo_wakename import NAME   # "Hey Jarvis", or the name in ECHO_WAKE_NAMES
import echo_barge   # interrupt Jarvis while it speaks (the wake word or a tap); ECHO_BARGE=off turns the voice part off
import echo_news   # 'give me the news' reads the dashboard's headlines; ECHO_NEWS=off turns off
import echo_dogcam   # 'privacy mode on/off' = the camera's lens cover; ECHO_DOGCAM=off turns off
import echo_messages   # household voice messages (answering machine); ECHO_MESSAGES=off turns off
import echo_art_guide   # 'what painting is this', 'tell me about this painting'; ECHO_ART_GUIDE=off turns off
import echo_ears   # 'tell me when the dryer buzzes', 'learn this sound'; ECHO_EARS=off turns off
import echo_loud   # TV loudness guard, started by voice; ECHO_LOUD=off turns off
import echo_lists   # shopping list (S7, ECHO_LISTS=off) and voice scenes (S9, ECHO_SCENES=off) through HA REST
LISTS = os.environ.get("ECHO_LISTS", "on").lower() not in ("0", "off", "false", "no")
SCENES = os.environ.get("ECHO_SCENES", "on").lower() not in ("0", "off", "false", "no")
import echo_weather   # outdoor weather in any wording, from weather.home; ECHO_WEATHER=off turns it off
import echo_tv   # TV voice control (TCL + onn box via HA remote.*); ECHO_TV=off turns it off
TVCTL = os.environ.get("ECHO_TV", "on").lower() not in ("0", "off", "false", "no")
import cooking as cooking_mod   # cooking mode (recipe steps, page www/cooking.html); ECHO_COOKING=off turns it off
COOKING = os.environ.get("ECHO_COOKING", "on").lower() not in ("0", "off", "false", "no")
import echo_calendar   # agenda from the shared Google calendar through HA (calendar.family; page www/agenda.html); ECHO_AGENDA=off turns it off
AGENDA = os.environ.get("ECHO_AGENDA", "on").lower() not in ("0", "off", "false", "no")
import art_idle   # idle art mode (page www/art.html); ECHO_ART=off, ECHO_ART_IDLE_MIN (10; 0 = off), ECHO_ART_HOURS (07:00-23:00)
ART_CFG = art_idle.config_from_env()
KITCHEN_POST_URL = os.environ.get("ECHO_KITCHEN_URL", "http://127.0.0.1:5101/api/kitchen")         # bridge, local port
KITCHEN_CMD_URL = os.environ.get("ECHO_KITCHEN_CMD_URL", "http://127.0.0.1:5101/api/kitchen_cmd")  # touch bar long poll
try:   # follow-up window after answers, no wake word (S6, echo_followup.py); ECHO_FOLLOWUP=off or ECHO_FOLLOWUP_S=0 turns it off
    import echo_followup
except ImportError:
    echo_followup = None
try:   # every request goes to the local model first (echo_brain.py, 2026-12-23); ECHO_BRAIN=on turns it on, the lanes below are the backup
    import echo_actions
    BRAIN = echo_actions.B.ENABLED
except Exception as _e:
    echo_actions, BRAIN = None, False
    print(f"brain not available ({type(_e).__name__}: {_e})", flush=True)
FOLLOWUP = echo_followup is not None and echo_followup.ENABLED and echo_followup.SECONDS > 0
try:   # how long a spoken yes/no question waits for "yes" / "no"; 0 turns the wait off
    CONFIRM_S = max(0.0, min(60.0, float(os.environ.get("ECHO_CONFIRM_S", "15"))))
except ValueError:
    CONFIRM_S = 15.0
REPLY_CAPTION = os.environ.get("ECHO_REPLY_CAPTION", "on").lower() not in ("0", "off", "false", "no")   # reply text as the overlay's caption
try:   # local model tier (outage fallback + unmatched speech); ECHO_LOCAL_TIER=off or an import failure = today's behaviour
    import echo_local_tier
except ImportError:
    echo_local_tier = None
LOCAL_TIER = echo_local_tier is not None and echo_local_tier.ENABLED
import spotify_echo  # Spotify plays in the background behind WallPanel; the mic stays on
try:   # one JSON line of metadata per wake word (echo_wakelog.py); ECHO_WAKELOG=off turns it off
    import echo_wakelog
except ImportError:
    echo_wakelog = None
WAKELOG = echo_wakelog is not None and echo_wakelog.ENABLED
try:   # one JSON line of numbers per request (echo_timing.py); ECHO_TIMING_LOG=off turns it off
    import echo_timing
except ImportError:
    echo_timing = None
try:   # wake STT gate (echo_wakegate.py): ECHO_WAKE_STT_GATE=off (default) | shadow | on
    import echo_wakegate
except Exception:
    echo_wakegate = None
WAKEGATE = echo_wakegate.MODE if echo_wakegate is not None else "off"
# Extra voice commands (Claude status, dog watcher, music volume): a pure matcher, no listener code.
# ECHO_VOICE_CMDS=0 turns them off; everything then routes exactly as before.
VOICE_CMDS_DIR = os.environ.get("ECHO_VOICE_CMDS_DIR", os.path.dirname(os.path.abspath(__file__)))
try:
    sys.path.insert(1, VOICE_CMDS_DIR)
    import voice_commands
except ImportError:
    voice_commands = None
VOICE_CMDS = voice_commands is not None and os.environ.get("ECHO_VOICE_CMDS", "1").lower() not in ("0", "off", "false", "no")
try:
    import echo_aec  # cancel the Echo's own playback (music, replies) from the mic; ECHO_AEC=off turns it off
except ImportError:
    echo_aec = None

# Host-side pre-EQ for everything the listener plays (replies, every streamed part, ack, chime):
# a speaker correction measured on 2026-11-25 (echo_preeq.py, preeq.json).
# Each WAV is shaped on its own, keeps its length and gets the same fixed gain, so streamed parts
# match at the seams. ECHO_PREEQ=off turns it off (kill switch); without numpy it passes through.
PREEQ = os.environ.get("ECHO_PREEQ", "on").lower() not in ("0", "off", "false", "no")
_preeq_mod = [None]


BARGE = echo_barge.enabled()


def preeq_wav(wav: bytes) -> bytes:
    if not PREEQ:
        return wav
    try:
        if _preeq_mod[0] is None:
            import echo_preeq
            _preeq_mod[0] = echo_preeq
        return _preeq_mod[0].process_wav(wav)
    except Exception:
        return wav


RATE, WIDTH = 16000, 2
CHUNK = 1280                      # samples per chunk (80 ms)
CHUNK_BYTES = CHUNK * WIDTH
CHUNK_S = CHUNK / RATE

SERIAL_USB = os.environ.get("ECHO_SERIAL_USB") or "no-usb-serial-set"
SERIAL_WIFI = os.environ.get("ECHO_SERIAL_WIFI", "192.0.2.10:5555")
HA_CONFIG_DIR = os.path.expanduser(os.environ.get("ECHO_HA_CONFIG_DIR", "~/homeassistant"))
SPICAP = "/data/local/tmp/echo-mic/spicap"
# spicap2 adds a 5th argument: stream the FPGA's DAC copy (SPI ch2, the echo reference) as the right
# channel of S16 stereo. A separate file name, so an old spicap can never be fed the 5th argument.
SPICAP_REF = os.environ.get("ECHO_SPICAP_REF", "/data/local/tmp/echo-mic/spicap2")
AEC_BACKEND = os.environ.get("ECHO_AEC", "speex").lower()
AEC_ON = echo_aec is not None and AEC_BACKEND not in ("0", "off", "none", "false", "no")
REF_SHIFT = int(os.environ.get("ECHO_AEC_REF_SHIFT", "0"))   # 0: no clipping even at full volume
PCM = "/dev/snd/pcmC0D22c"
WAKE = ("127.0.0.1", 10400)
WHISPER = ("127.0.0.1", int(os.environ.get("ECHO_WHISPER_PORT", "10300")))
TTS = ("127.0.0.1", int(os.environ.get("ECHO_TTS_PORT", "10201")))   # Kokoro Wyoming (fallback if the bridge is down)
BRIDGE = "http://127.0.0.1:5100"
HA_API = os.environ.get("ECHO_HA_URL", "http://127.0.0.1:8123")
HA_ENV_FILE = os.path.expanduser(os.environ.get("ECHO_ENV_FILE", "~/.config/echo-listener/env"))
HA_PIPELINES = os.path.join(HA_CONFIG_DIR, ".storage", "assist_pipeline.pipelines")
HA_TIMEOUT = 15.0
# HA conversation error codes meaning "the sentence did not apply" (HA default_agent._MATCH_ERROR_CODES), not
# "HA tried to act and failed" (failed_to_handle, unknown): these go to the local tier (ask_home_assistant).
HA_NO_MATCH_CODES = ("no_intent_match", "no_valid_targets")
VOICE_URL = os.environ.get("ECHO_VOICE_URL", "http://127.0.0.1:5101/api/voice_state")  # bridge, localhost-only port
MQTT = ("127.0.0.1", 1883)
DOGWATCH = os.environ.get("ECHO_DOGWATCH_URL", "http://127.0.0.1:5191")   # loopback only; the dog-camera service since 2026-12-13 (dogwatch was :5180)
# Intercom: phone-remote plays the owner's voice on the Echo from the camera view and writes
# the wall-clock time its clip ends (+1 s) to this file; the mic ignores the Echo until then, like a reply.
INTERCOM_MUTE_FILE = os.path.expanduser(os.environ.get("ECHO_INTERCOM_MUTE_FILE",
                                                       "~/.local/state/phone-remote/intercom-mute"))
_intercom_cache = [0.0, 0.0]    # [checked at (monotonic), mute until (epoch)]


def intercom_muted() -> bool:
    """True while a phone intercom clip plays. Re-reads the file at most every 0.25 s; any error = not muted."""
    now = time.monotonic()
    if now - _intercom_cache[0] >= 0.25:
        _intercom_cache[0] = now
        try:
            with open(INTERCOM_MUTE_FILE) as f:
                until = float(f.read(32).strip() or 0)
            _intercom_cache[1] = until if until <= time.time() + 40.0 else 0.0   # a bad far-future value is ignored
        except (OSError, ValueError):
            _intercom_cache[1] = 0.0
    return time.time() < _intercom_cache[1]
# Highest Echo media volume a voice command may set. Default = the HA automation's own ceiling
# (voice_echo_volume clamps to 1..15); a lower number only ever makes voice quieter.
VOICE_VOLUME_CAP = max(1, min(15, int(os.environ.get("ECHO_VOICE_VOLUME_CAP", "15"))))
# Phase 1: intents whose back ends exist today (read-only answers, dog pause/resume, volume via HA)
VOICE_INTENTS = frozenset({"general.repeat", "claude.sessions", "claude.attention", "dog.where", "dog.on_bed",
                           "dog.bed_time", "dog.activity", "dog.last_move", "dog.dark", "dog.person", "dog.pause",
                           "dog.resume", "volume.up", "volume.down", "volume.set",
                           "spotify.show_video", "spotify.hide_video"})
# 'show the video' brings Spotify's landscape video player in front; the automatic return and the
# rotation guard run in a background watcher (spotify_echo.watch_tick). ECHO_VIDEO_WATCH=0 turns it off.
VIDEO_WATCH = os.environ.get("ECHO_VIDEO_WATCH", "1").lower() not in ("0", "off", "false", "no")
TOPIC = os.environ.get("ECHO_WALLPANEL_TOPIC", "wallpanel/mywallpanel") + "/command"
HA = os.environ.get("ECHO_HA_LAN_URL", "http://192.0.2.20:8123").rstrip("/") + "/local"   # what the Echo opens
WAV_HOST_PATH = os.path.join(HA_CONFIG_DIR, "www", "claude_reply.wav")
CLAUDE_URL = HA + "/claude-dashboard.html"
HOME_URL = HA + "/dashboard.html"
COOK_URL = HA + "/cooking.html"   # cooking mode's page 
AGENDA_URL = HA + "/agenda.html?v=1"   # agenda page; the events ride in the #fragment 
ART_URL = HA + "/art.html?sec=" + str(max(10, min(3600, int(os.environ.get("ECHO_ART_SEC", "60") or 60))))   # idle art page (deploy-art.sh)
# Touch-bar presses on the cooking page: "repeat" reads the step aloud, the rest only change the screen
# (the full-screen voice overlay would hide the step while it speaks). all | repeat | off.
COOK_BUTTON_SPEECH = os.environ.get("ECHO_COOKING_BUTTON_SPEECH", "repeat").lower()

PLAY_DELAY = 1.0      # reply WAV: WallPanel fetch + start latency (upper bound, used for the mute)
COOLDOWN = 0.6        # quiet time after the Echo stops speaking (was 1.5)
VAD_START_WAIT = 4.0  # counted from the wake detection now (was from the end of the 3.3 s "Yes?" mute)
VAD_SILENCE = 0.8     # end of command after this much quiet (was 1.2)
VAD_SILENCE_SHORT = 1.1   # ... or this much while less than VAD_SHORT_SPEECH has been said
VAD_SHORT_SPEECH = 0.6    # (a pause after "Claude," or "What's the" is not the end)
VAD_MAX = 12.0
PREROLL_CHUNKS = 5        # 400 ms kept before the speech start (soft first words like "Open" were clipped at 240 ms)
WAKE_TAIL = 0.4           # a burst shorter than this, starting this soon after the wake, is the wake word's tail
MAX_GAP_CHUNKS = 4        # pauses inside a command are sent to Whisper as at most 320 ms: the Whisper
                          # server ends an utterance after 0.5 s of silence (--vad-endpointing 0.5) and
                          # drops the rest, which cut "What's the ... temperature upstairs" to "What's the"
# Speed: after SPEC_QUIET of quiet the audio so far is transcribed on a second
# connection while we keep listening. If no more speech comes, that transcript is used at the
# endpoint (no decode wait). If it is a complete short command (navigation, or one of
# COMPLETE_PHRASES), the command ends right away instead of waiting the full VAD_SILENCE.
# "Claude ..." questions and all other phrases always wait.
SPEC_QUIET = int(os.environ.get("ECHO_SPEC_QUIET_CHUNKS", "5"))      # 5 x 80 ms = 0.40 s (was 6)
EARLY_END = os.environ.get("ECHO_EARLY_END", "1").lower() in ("1", "on", "true", "yes")
# A finished-sounding Home Assistant question that is not on the list may also end early, after a
# little more quiet (see sounds_complete()). ECHO_EARLY_GENERAL=0 turns this off.
EARLY_GENERAL = os.environ.get("ECHO_EARLY_GENERAL", "1").lower() in ("1", "on", "true", "yes")
GENERAL_QUIET = 7             # 7 x 80 ms = 0.56 s of quiet (VAD_SILENCE is 0.8 s)
EARLY_MIN_SPEECH = 0.2    # never early-end a burst shorter than this (was 0.5: "Go home" is often
                          # only 0.3-0.4 s of loud audio, so it always waited the 1.1 s short-speech
                          # endpoint; a wake-word tail cannot pass complete_command(), so this is safe)
SPEC_MIN_SPEECH = 0.2     # start the speculative transcription once this much has been said (was WAKE_TAIL)
SPEAKING_DELAY = 0.2      # measured 2026-11-21: Echo playback starts 0.1-0.4 s after the MQTT message
# Assist phrases that are complete as said (nothing sensible follows them after a pause).
# "What's the temperature" is left out on purpose: "... upstairs" may follow.
COMPLETE_PHRASES = frozenset("""what time is it|what's the time|whats the time|what is the time
    |what's the date|whats the date|what is the date|what day is it|what's today's date
    |what's the weather|whats the weather|what is the weather|how's the weather|hows the weather
    |how humid is it|what's the humidity|whats the humidity|what is the humidity
    |volume up|volume down|full brightness|dim the screen
    |what's the temperature upstairs|whats the temperature upstairs|what is the temperature upstairs
    |what's the temperature downstairs|whats the temperature downstairs|what is the temperature downstairs
    |what's the temperature outside|whats the temperature outside|what is the temperature outside
    |what's the temperature inside|whats the temperature inside|what is the temperature inside
    |is the tv on|is the tv off""".replace("\n", "").split("|"))
COMPLETE_PHRASES = frozenset(" ".join(p.split()) for p in COMPLETE_PHRASES)
# Reply audio. Long replies are spoken in two parts: the first sentence is synthesized and played
# at once, the rest is synthesized while it plays and starts when it ends (Kokoro on the CPU needs
# ~0.25 s per second of speech, so a 16 s answer took 4 s before the first sound).
SPLIT_MIN_CHARS = int(os.environ.get("ECHO_SPLIT_MIN_CHARS", "50"))   # 0 = never split
SPLIT_FIRST_MIN = 25          # a first sentence shorter than this takes the next one along
SEAM_EARLY = -0.08            # publish part two this long before part one's last word ends; negative =
                              # after. A new audio command stops the current sound at once (measured:
                              # part two then starts ~0.05 s later), so it must come after the words.
# Streaming: the reply is cut at sentence ends into parts that are synthesized one after
# another in the background while earlier parts play, so a long rest never leaves a gap after part one.
# Part one is the first sentence (as before); each later part holds as many whole sentences as fit in
# STREAM_GROW x the previous part's length, so its synthesis (Kokoro ~0.16 s per s of speech, measured
# 2026-11-25) always ends long before the previous part does, with the fewest seams (each seam is a new
# WallPanel play command: ~0.1-0.2 s of extra silence, never gapless). ECHO_TTS_STREAM=off restores the
# old two-part split exactly.
TTS_STREAM = os.environ.get("ECHO_TTS_STREAM", "on").lower() not in ("0", "off", "false", "no")
STREAM_GROW = max(1.0, float(os.environ.get("ECHO_TTS_STREAM_GROW", "3")))
STREAM_LAST_MIN = 20          # a last sentence shorter than this joins the one before it
SEAM_START_GUESS = 0.15       # publish -> sound for part 2+, when the Echo's audio log did not see it
ABBREVS = frozenset("""mr mrs ms dr prof sr jr st mt ft vs etc eg ie inc ltd co corp no vol fig approx
    jan feb mar apr jun jul aug sep sept oct nov dec mon tue tues wed thu thur thurs fri sat sun
    us uk un eu am pm""".split())
ONSET_RMS = 1500              # the Echo's own reply in its mic (speaker peaks at RMS 4000-5600, room ~200)
PLAY_START_GUESS = 0.5        # publish -> first sound, when neither the mic nor the Echo's audio log saw it
TTS_CACHE_MAX = 48
TTS_PREWARM = ("Done.", "Sorry, Home Assistant did not answer.", "Sorry, Home Assistant had no answer.",
               "Say Claude, then your question.", "Sorry, the Claude bridge did not answer.",
               # added 2026-11-23: HA's no-match answer (seen 4x today) and the fixed Spotify/voice replies
               "Sorry, I couldn't understand that", "Sorry, Spotify did not answer.", "Nothing is playing.",
               "Nothing is playing on Spotify.", "This one is audio only.", "I have not said anything yet.",
               "The dog watcher is not answering.", "I could not reach the Claude bridge.",
               "Dog detection is off. The live dog camera is on the phone remote.")   # voice_commands.DOG_OFF_REPLY
# Replies cached on disk too, so a restart does not lose them and any reply heard before
# (HA's "Turned on the light", a dog answer...) is ready at once. Short replies only (TTS_CACHE_CHARS),
# never a Claude answer. The folder is per TTS voice (from the TTS server's describe), so a new voice
# never plays old audio. ECHO_TTS_DISK_CACHE="" turns it off.
TTS_DISK_CACHE = os.path.expanduser(os.environ.get("ECHO_TTS_DISK_CACHE", "~/.cache/echo-listener/tts"))
TTS_DISK_MAX = 400
TTS_CACHE_CHARS = 120
# Home Assistant answers "what time is it" with just "3:45 PM" and the date as "November 23rd, 2026"
# (checked 2026-11-23). The next minute's time and today's date are synthesized ahead in the background
# (one ~0.35 s Kokoro call a minute, only while idle), so those answers play with no TTS wait.
# ECHO_TTS_CLOCK=0 turns it off; a format mismatch is only a cache miss.
TTS_CLOCK = os.environ.get("ECHO_TTS_CLOCK", "1").lower() not in ("0", "off", "false", "no")


def ha_time_text(t: time.struct_time) -> str:
    return f"{t.tm_hour % 12 or 12}:{t.tm_min:02d} {'AM' if t.tm_hour < 12 else 'PM'}"


def ha_date_text(t: time.struct_time) -> str:
    d = t.tm_mday
    suf = "th" if 10 <= d % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")
    return f"{time.strftime('%B', t)} {d}{suf}, {t.tm_year}"
# Optional wake chime instead of a spoken "Yes?" (the on-screen orb is the main cue). Default off.
CHIME = os.environ.get("ECHO_CHIME", "0").lower() in ("1", "on", "true", "yes")
CHIME_DELAY = float(os.environ.get("ECHO_CHIME_DELAY", "0.5"))   # MQTT publish -> sound on the Echo
CHIME_HOST_PATH = os.path.join(HA_CONFIG_DIR, "www", "echo_chime.wav")
# If set (with ECHO_CHIME=1), the wake sound is this short phrase in the Kokoro voice, made once at
# startup and cached, instead of the tone. It never sits on the wake path: capture starts at once.
ACK_TEXT = os.environ.get("ECHO_ACK_TEXT", "").strip()
# The ack window: Kokoro's "Yes?" is 0.80 s, of which only 0.04-0.54 s is voice, and the
# old fixed window (0.35-1.65 s after the wake) kept speech starts out of the VAD for 1.65 s. Now the
# clip is trimmed to its voice (silence only, short fades), and the window is where the ack really
# is: from the wake to ACK_PLAY_GUESS + clip + margin, moved later if the ack is heard later in the
# mic. Audio said over the ack is kept, and a leading "Yes" that leaks into the transcript is removed.
ACK_PLAY_GUESS = 0.3          # wake -> ack sound (measured 0.02-0.95 s; the mic corrects it)
ACK_MARGIN = 0.12
MUSIC_STOP_S = 0.35           # Web API pause -> music silent on the Echo (see media_duck)
# Window rescue: a command said right after "Jarvis" (in one breath, or over the ack or the
# music cut) fell entirely inside the ignore window above and was never counted by the VAD ("Hey Jarvis,
# pause" -> "no speech within 4 s"), or lost its first word ("open Claude" -> "and clawed"). Now, when the
# window closes with loud audio in it (or the wake word ran straight into more speech), that audio plus
# the 0.4 s before the wake is transcribed once (~0.1 s). If it holds words besides "Jarvis" and the
# ack's own "Yes", the command started there: those chunks go to the speech model and the VAD carries
# on from them. A transcript that is only the wake word or the ack is dropped instead of answered.
# ECHO_WINDOW_STT=0 restores the old behaviour.
WINDOW_STT = os.environ.get("ECHO_WINDOW_STT", "1").lower() not in ("0", "off", "false", "no")
# No "Yes?" over a command already being said: when the wake word ran straight into more speech (the last
# 80 ms chunk before the detection is loud; after a pause the detection comes 0.16-0.43 s after "Jarvis"
# ends, so that chunk is quiet), the ack is
# not played, so it cannot cover the command's first word. The on-screen orb still shows at once.
# ECHO_ACK_SKIP_TALKING=0 always plays it.
ACK_SKIP_TALKING = os.environ.get("ECHO_ACK_SKIP_TALKING", "1").lower() not in ("0", "off", "false", "no")
# Optionally hold the ack this long (s) after the wake and skip it if speech starts meanwhile (a command
# begun right at the detection). Costs that much ack delay every time; 0 = publish at once (default).
ACK_HOLD = max(0.0, min(0.4, float(os.environ.get("ECHO_ACK_HOLD", "0"))))
# The Echo's SPI microphone driver can panic the whole kernel (NULL deref in mtk_spi_interrupt after an
# "SPI transfer timed out") when the CPU is starved, which a Spotify video does (reboot seen 2026-11-22).
# So the mic stream is stopped while any app other than the WallPanel dashboard is in front.
MIC_GUARD = os.environ.get("ECHO_MIC_GUARD", "1").lower() not in ("0", "off", "false", "no")
MIC_GUARD_POLL = 3.0
# A voice search can leave Spotify on screen with nothing playing, and the Echo deaf. After this many
# seconds of that, the dashboard is brought back (the guard itself is unchanged). ECHO_SPOTIFY_RETURN_S=0 = off.
SPOTIFY_RETURN_S = float(os.environ.get("ECHO_SPOTIFY_RETURN_S", "30"))
SPOTIFY_CHECK_S = 9.0     # each check costs the Echo two dumpsys calls
# Tap to talk: the wake word cannot be heard over loud music, so the home dashboard's
# "Talk" button starts the same flow the wake word does (ack, music pause, capture, endpointing,
# handle), without "hey jarvis". Path: page -> nginx 8443 /bridge/api/voice_tap (host + Echo
# allowlist) -> claude_bridge -> GET /api/voice_tap long poll on the bridge's 127.0.0.1-only port
# (5101), read here. A tap while a command is being heard is ignored; a tap during a reply is kept
# and served when the reply ends. ECHO_TAP=off is the kill switch (no polling; taps do nothing).
TAP = os.environ.get("ECHO_TAP", "on").lower() not in ("0", "off", "false", "no")
TAP_URL = os.environ.get("ECHO_TAP_URL", "http://127.0.0.1:5101/api/voice_tap")
TAP_START_WAIT = float(os.environ.get("ECHO_TAP_START_WAIT", "6.0"))   # tap -> first word (wake: VAD_START_WAIT)
TAP_MAX_AGE = 90.0        # s; a queued tap older than this (a very long reply) is dropped
TAP_FRESH = 10.0          # s; a tap the bridge took longer ago than this (poll was down) is not served


LOG_TEXT = os.environ.get("ECHO_LOG_TEXT", "on").lower() not in ("0", "off", "false", "no")


def T(x):
    """What was said or answered, for the log: the words themselves only with ECHO_LOG_TEXT=on, else how many there were."""
    return x if LOG_TEXT or not x else f"({len(str(x).split())} words)"


_ERR_DETAIL = re.compile(r"\b(\w*(?:Error|Exception|Refused|Timeout|Bad)): .*", re.S)


def log(msg):
    if not LOG_TEXT:        # an error's text can repeat what was asked for: its name is enough
        msg = _ERR_DETAIL.sub(r"\1", str(msg))
    print(time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d} {msg}", flush=True)


def rms(chunk: bytes) -> float:
    a = array.array("h", chunk)
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


# ---------------- Wyoming protocol ----------------

async def wy_send(w, etype, data=None, payload=b""):
    hdr = {"type": etype, "data": data or {}}
    if payload:
        hdr["payload_length"] = len(payload)
    w.write(json.dumps(hdr).encode() + b"\n" + payload)
    await w.drain()


async def wy_recv(r):
    line = await r.readline()
    if not line:
        raise ConnectionError("wyoming connection closed")
    hdr = json.loads(line)
    data = hdr.get("data") or {}
    if hdr.get("data_length"):
        data.update(json.loads(await r.readexactly(hdr["data_length"])))
    payload = await r.readexactly(hdr["payload_length"]) if hdr.get("payload_length") else b""
    return hdr.get("type"), data, payload


AUDIO_FMT = {"rate": RATE, "width": WIDTH, "channels": 1}


# Qwen3-ASR (a speech-LLM STT) writes a filler word for non-speech: on 70 ESC-50 noise clips it
# returned "The." 54 times (voice-model-survey 2026-11-23); Parakeet returns "". With
# the filter on (default) a transcript that is only one of these words counts as empty;
# ECHO_STT_NOISE_FILTER=0 turns it off. Parakeet never gives these alone, so it is harmless there.
STT_NOISE_FILTER = os.environ.get("ECHO_STT_NOISE_FILTER", "1").lower() not in ("0", "off", "false", "no")
_STT_NOISE = {"the", "hmm", "hm", "ah", "uh", "um", "mm", "i", "a", "laughter", "cough", "hey", "oh"}


# With a bias prompt, Qwen3-ASR sometimes reads the prompt back instead of the speech ("Vocabulary: Claude,
# Spotify, Jarvis, Echo, thermostat, living room, kitchen." for "no"; 5 of 830 survey clips). Such a
# transcript (it starts "Vocabulary" or lists 4+ of the prompt's words) also counts as empty.
_STT_PROMPT_WORDS = {w.strip().lower() for w in os.environ.get(
    "ECHO_STT_PROMPT_WORDS", "claude,spotify,jarvis,echo,thermostat,living room,kitchen").split(",") if w.strip()}


def stt_clean(text) -> str:
    t = NAME.heard((text or "").strip())
    if not STT_NOISE_FILTER:
        return t
    low = t.lower()
    if re.sub(r"[^a-z ]", "", low).strip() in _STT_NOISE:
        return ""
    items = [i.strip(" .!?") for i in low.split(",")]
    if low.startswith("vocabulary") or (len(items) >= 4 and sum(i in _STT_PROMPT_WORDS for i in items) >= 4):
        return ""
    return t


def wake_names(args=None) -> list:
    """The wake word models to ask the wake word container for."""
    asked = getattr(args, "wake", None)
    return asked.split(",") if asked else list(NAME.models)


async def transcribe(pcm: bytes) -> str:
    r, w = await asyncio.wait_for(asyncio.open_connection(*WHISPER), 5)
    try:
        await wy_send(w, "transcribe", {"language": "en"})
        await wy_send(w, "audio-start", AUDIO_FMT)
        for i in range(0, len(pcm), 8192):
            await wy_send(w, "audio-chunk", AUDIO_FMT, pcm[i:i + 8192])
        await wy_send(w, "audio-stop")
        while True:
            t, d, _ = await asyncio.wait_for(wy_recv(r), 60)
            if t == "transcript":
                return stt_clean(d.get("text"))
            if t == "error":
                raise RuntimeError(d.get("text"))
    finally:
        w.close()


class WhisperStream:
    """One Wyoming transcription, fed while the person is still talking. The server
    (faster-whisper) decodes only at audio-stop, but opening early lets it refresh its
    Home Assistant names prompt and write the audio while we listen."""

    def __init__(self):
        self.r = self.w = None
        self.sent = 0
        self.buf = []             # everything sent, for the speculative transcription

    async def open(self):
        self.r, self.w = await asyncio.wait_for(asyncio.open_connection(*WHISPER), 5)
        await wy_send(self.w, "transcribe", {"language": "en"})
        await wy_send(self.w, "audio-start", AUDIO_FMT)

    async def send(self, chunk):
        await wy_send(self.w, "audio-chunk", AUDIO_FMT, chunk)
        self.sent += len(chunk)
        self.buf.append(chunk)

    async def finish(self) -> str:
        await wy_send(self.w, "audio-stop")
        try:
            while True:
                t, d, _ = await asyncio.wait_for(wy_recv(self.r), 60)
                if t == "transcript":
                    return stt_clean(d.get("text"))
                if t == "error":
                    raise RuntimeError(d.get("text"))
        finally:
            self.close()

    def close(self):
        if self.w:
            self.w.close()
        self.r = self.w = None


def trim_wav(wav: bytes, lead=0.01, tail=0.03, fade_in=0.005, fade_out=0.03) -> bytes:
    """Cut a 16-bit mono WAV down to its voice: leading silence up to `lead` before the first block
    above 2 % of the peak, trailing silence from `tail` after the last block above 1 % (the "s" of
    "Yes?" decays to ~1 %), with short cosine fades so nothing clicks. Only silence is removed."""
    rate = struct.unpack("<I", wav[24:28])[0]
    a = array.array("h", wav[44:44 + (len(wav) - 44) // 2 * 2])
    if not a:
        return wav
    b = max(1, rate // 100)
    env = [max(map(abs, a[i:i + b])) for i in range(0, len(a), b)]
    peak = max(env) or 1
    first = next((i for i, v in enumerate(env) if v > peak * 0.02), 0)
    last = max((i for i, v in enumerate(env) if v > peak * 0.01), default=len(env) - 1)
    s0 = max(0, first * b - int(lead * rate))
    s1 = min(len(a), (last + 1) * b + int(tail * rate))
    out = a[s0:s1]
    nin, nout = int(fade_in * rate), int(fade_out * rate)
    for i in range(min(nin, len(out))):
        out[i] = int(out[i] * (0.5 - 0.5 * math.cos(math.pi * i / nin)))
    for i in range(min(nout, len(out))):
        j = len(out) - 1 - i
        out[j] = int(out[j] * (0.5 - 0.5 * math.cos(math.pi * i / nout)))
    return make_wav(out.tobytes(), rate)


_ACK_LEAK = re.compile(r"^\s*(?:(?:hey |ok )?jarvis[,.!?]*\s*)?(?:yes|yeah|yep|yes sir)\b[.?!,]*\s+(?=\S)", re.I)


_WAKE_LEAD = re.compile(r"^\W*(?:(?:hey|hi|ok|okay|a)[\s,.!]+)?(?:jarvis|jervis|travis|jarvi)\b[\s,.!?]*", re.I)
_ACK_ONLY = re.compile(r"^\W*(?:(?:yes|yeah|yep|yes sir)\W*)+$", re.I)
_ACK_TAIL = re.compile(r"(?<=\S),?\s+(?:yes|yeah|yep)[.?!]*\s*$", re.I)


def window_words(text: str) -> str:
    """What is left of a transcript once the wake word and the ack's "Yes" are taken out ("" = nothing
    was said but those)."""
    t = _WAKE_LEAD.sub("", text or "")
    t = strip_ack(t)
    if _ACK_ONLY.match(t):
        return ""
    return t.strip() if re.search(r"[A-Za-z0-9]", t) else ""


def window_fallback(text, win_heard: str):
    """The final transcript of a command said inside the ack window sometimes comes back empty
    or only "Yes." although the window transcript had the words (window "Yes. Show
    Claude!", final ''). Then the window transcript is used."""
    if win_heard and window_words(win_heard) and not window_words(text or ""):
        return win_heard
    return text


def strip_ack(text: str) -> str:
    """'Yes. Play the Red Hot Chili Peppers?' -> 'Play the Red Hot Chili Peppers?' (the Echo's own
    "Yes?" ack heard in the mic). A bare "Yes." is left alone."""
    return _ACK_LEAK.sub("", text, count=1)


def make_chime(rate=24000) -> bytes:
    """A soft 200 ms two-note chime (E6 then A6, sine with a little 2nd harmonic)."""
    out = array.array("h")
    for f, dur in ((1318.5, 0.08), (1760.0, 0.12)):
        n = int(rate * dur)
        for i in range(n):
            t = i / rate
            env = min(1.0, i / (0.006 * rate)) * math.exp(-t * 18)     # 6 ms attack, quick decay
            v = math.sin(2 * math.pi * f * t) + 0.15 * math.sin(4 * math.pi * f * t)
            out.append(int(6000 * env * v))
    return make_wav(out.tobytes(), rate)


async def synthesize(text: str) -> bytes:
    """Kokoro Wyoming TTS (direct) -> complete WAV bytes."""
    r, w = await asyncio.wait_for(asyncio.open_connection(*TTS), 5)
    try:
        await wy_send(w, "synthesize", {"text": text})
        fmt, pcm = {}, []
        while True:
            t, d, p = await asyncio.wait_for(wy_recv(r), 30)
            if t == "audio-start":
                fmt = d
            elif t == "audio-chunk":
                pcm.append(p)
            elif t == "audio-stop":
                break
            elif t == "error":
                raise RuntimeError(d.get("text"))
        return make_wav(b"".join(pcm), fmt.get("rate", 24000), fmt.get("channels", 1))
    finally:
        w.close()


def make_wav(pcm, rate, channels=1):
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16) +
            b"data" + struct.pack("<I", len(pcm)) + pcm)


def wav_seconds(wav: bytes) -> float:
    ch, rate, bits = struct.unpack("<HI", wav[22:28]) + (struct.unpack("<H", wav[34:36])[0],)
    return (len(wav) - 44) / (rate * ch * bits // 8)


# ---------------- Echo output (MQTT + WAV) ----------------

def mqtt_publish(topic: str, msg: str):
    """Minimal MQTT 3.1.1 CONNECT + QoS0 PUBLISH + DISCONNECT (broker is anonymous, local)."""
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
    var = s("MQTT") + b"\x04\x02" + struct.pack(">H", 30) + s(f"echo-listener-{os.getpid()}")
    pub = s(topic) + msg.encode()
    with socket.create_connection(MQTT, 5) as k:
        k.sendall(b"\x10" + rl(len(var)) + var)
        ack = k.recv(4)
        if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
            raise RuntimeError(f"MQTT connack {ack!r}")
        k.sendall(b"\x30" + rl(len(pub)) + pub + b"\xe0\x00")


def navigate(url):
    mqtt_publish(TOPIC, json.dumps({"url": url}))


DEVTOOLS_PORT = 9390


def _adb_run(args, timeout=6):
    """Run an adb command against the Echo (USB serial first, then Wi-Fi). Returns stdout or None."""
    for serial in (SERIAL_USB, SERIAL_WIFI):
        try:
            r = subprocess.run(["adb", "-s", serial] + args, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            return r.stdout
    return None


def wallpanel_resumed() -> bool:
    out = _adb_run(["shell", "dumpsys window | grep -m1 mCurrentFocus"])
    return bool(out) and "xyz.wallpanel.app" in out


_wp_pid = [None]


def _front_cpuset():
    """True/False: is WallPanel's process in the top-app cpuset (the app in front)? None: unknown
    (no cached pid, the pid is no longer WallPanel, or adb failed)."""
    pid = _wp_pid[0]
    if not pid:
        return None
    out = (_adb_run(["shell", f"grep -q '^xyz.wallpanel.app' /proc/{pid}/cmdline 2>/dev/null || echo GONE; "
                              f"grep -qx {pid} /dev/cpuset/top-app/cgroup.procs && echo FRONT || echo NO"]) or "").split()
    if not out or "GONE" in out:
        _wp_pid[0] = None
        return None
    return out[-1] == "FRONT"


def _resumed_and_pid() -> bool:
    if wallpanel_resumed():
        p = (_adb_run(["shell", "pidof xyz.wallpanel.app"]) or "").strip().split(" ")[0]
        _wp_pid[0] = p if p.isdigit() else None
        return True
    return False


def wallpanel_front_fast(trust="yes") -> bool:
    """Cheap wallpanel_resumed() for the mic guard's 3 s polls. `dumpsys window` costs the Echo's
    system_server ~0.18 s of CPU per call (6 % of a core at one call per 3 s); this reads the top-app
    cpuset instead, which holds the process of the app in front. Only the answer that cannot hurt is
    trusted, the other one is confirmed with dumpsys:
      trust="yes" (mic running, watching for another app): a cpuset "front" is trusted.
      trust="no"  (mic paused, waiting for the dashboard): a cpuset "not front" is trusted, so the
                  mic never resumes on the cheap check alone, and Spotify in front costs no dumpsys."""
    c = _front_cpuset()
    if trust == "yes" and c is True:
        return True
    if trust == "no" and c is False:
        return False
    return _resumed_and_pid()


import threading as _threading
_pages_lock = _threading.Lock()


ART_TITLE = {"raw": "", "seen": 0.0}   # the painting the art page last showed, read from its page title


def wallpanel_pages():
    """One reader at a time (stabilize 2026-11-25): every reader forwards the SAME host port 9390 and removes it
    when done, so the idle-art probe and a navigation check running together could pull the forward out from
    under each other (a false 'NOT confirmed' and a resent page, or an 'unknown' page)."""
    with _pages_lock:
        return _wallpanel_pages_unlocked()


def _wallpanel_pages_unlocked():
    """URLs of WallPanel's visible WebView pages, read straight from its debug socket (None if unreadable).
    Hidden pages are left out: WallPanel can keep an older, hidden dashboard.html alive (a stacked
    activity), which made every "home" check pass whatever the screen showed (seen 2026-11-23)."""
    pid = (_adb_run(["shell", "pidof xyz.wallpanel.app"]) or "").strip().split(" ")[0]
    if not pid.isdigit():
        return None
    if _adb_run(["forward", f"tcp:{DEVTOOLS_PORT}", f"localabstract:webview_devtools_remote_{pid}"]) is None:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{DEVTOOLS_PORT}/json", timeout=3) as r:
            out = []
            for t in json.loads(r.read()):
                try:
                    if json.loads(t.get("description") or "{}").get("visible") is False:
                        continue
                except ValueError:
                    pass
                url = str(t.get("url", ""))
                if url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] == "art.html" and t.get("title"):
                    ART_TITLE.update(raw=str(t["title"]), seen=time.monotonic())   # "Title | Artist | Year" (echo_art_guide)
                out.append(url)
            return out
    except (OSError, ValueError):
        return None
    finally:
        _adb_run(["forward", "--remove", f"tcp:{DEVTOOLS_PORT}"], timeout=4)


def _page_is(pages, want):
    return any(u.rstrip("/").rsplit("/", 1)[-1].split("?")[0] == want for u in pages or [])


def navigate_verified(url, tries=3, wait=3.0):
    """Publish a page change and confirm on the Echo that the page actually changed; resend if not.
    WallPanel only acts on a url command while its activity is resumed (no queue, no retry), and MQTT QoS 0
    gives no delivery confirmation, so a lost command is retried. Returns (ok, attempts); ok None = unverifiable."""
    want = url.rsplit("/", 1)[-1].split("?")[0]
    for attempt in range(1, tries + 1):
        navigate(url)
        end = time.monotonic() + wait
        seen_any = False
        while time.monotonic() < end:
            time.sleep(0.5)
            pages = wallpanel_pages()
            if pages is None:
                continue
            seen_any = True
            if _page_is(pages, want):
                return True, attempt
        if not seen_any:
            log("nav: could not read WallPanel's page; sent twice, unverified")
            time.sleep(1.0)
            navigate(url)
            return None, attempt + 1
        log(f"nav: Echo did not show {want} within {wait:.0f}s (attempt {attempt}/{tries}); resending")
    return False, tries


def ensure_wallpanel_front(timeout=4.0) -> str:
    """Make sure WallPanel is the resumed app before a page command, without disturbing it when it already is:
    an `am start` on a front WallPanel forces a pause/resume gap in which the url command is lost."""
    if wallpanel_resumed():
        return "already in front"
    _adb_am_start(["-n", WALLPANEL_ACT, "-f", "0x00020000"])
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(0.3)
        if wallpanel_resumed():
            time.sleep(0.6)       # let onResume register the url receiver
            return "raised"
    return "raise not confirmed"


WALLPANEL_ACT = "xyz.wallpanel.app/.ui.activities.BrowserActivityNative"
SPOTIFY_ACT = "com.spotify.music/.MainActivity"


def _adb_am_start(args) -> bool:
    for serial in (SERIAL_USB, SERIAL_WIFI):
        try:
            r = subprocess.run(["adb", "-s", serial, "shell", "am", "start"] + args,
                               capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0 and "Error" not in r.stdout:
            return True
    return False


def front_dashboard() -> bool:
    """Bring the WallPanel dashboard in front of another app (e.g. Spotify) without
    recreating it (REORDER_TO_FRONT), so its page and state stay as they are."""
    return _adb_am_start(["-n", WALLPANEL_ACT, "-f", "0x00020000"])


def open_spotify() -> bool:
    return _adb_am_start(["-n", SPOTIFY_ACT])


def play_wav(wav: bytes) -> float:
    """Put the WAV where HA serves it and tell WallPanel to play it. Returns its length (s)."""
    wav = preeq_wav(wav)
    try:
        with open(WAV_HOST_PATH, "wb") as f:
            f.write(wav)
    except OSError:
        subprocess.run(["docker", "exec", "-i", "homeassistant", "sh", "-c",
                        "cat > /config/www/claude_reply.wav"], input=wav, check=True, timeout=20)
    mqtt_publish(TOPIC, json.dumps({"audio": f"{HA}/claude_reply.wav?t={time.time():.3f}"}))
    return wav_seconds(wav)


def stop_playback():
    """Stop whatever WallPanel is playing now: a new audio command replaces it, so publish 0.1 s of silence."""
    play_wav(echo_barge.silence_wav())


_AUD_TS = re.compile(r"^(\d\d-\d\d \d\d:\d\d:\d\d):(\d{3}) (.*)$")


def echo_play_started(t_pub, timeout=1.6):
    """Monotonic host time at which WallPanel's MediaPlayer started playing after t_pub (a host
    monotonic time), read from the Echo's audio event log (`dumpsys audio`, ~16 ms of system_server
    CPU per read). None if not seen within timeout. Works at any volume, unlike the mic."""
    import datetime
    end = t_pub + timeout
    time.sleep(0.25)
    while True:
        pid = _wp_pid[0] or (_adb_run(["shell", "pidof xyz.wallpanel.app"]) or "").strip().split(" ")[0]
        if not pid or not str(pid).isdigit():
            return None
        t0 = time.monotonic()
        out = _adb_run(["shell", f"echo UID $(stat -c %u /proc/{pid}); date '+%m-%d %H:%M:%S.%N'; "
                                 "dumpsys audio | sed -n '/playback activity as reported/,/^$/p' | tail -40"],
                       timeout=4)
        t_mid = (t0 + time.monotonic()) / 2
        if not out:
            return None
        lines = out.splitlines()
        try:
            uid = lines[0].split()[1]
            yr = time.localtime().tm_year   # (a year keeps strptime from warning; only differences are used)
            now = datetime.datetime.strptime(f"{yr}-{lines[1][:21]}", "%Y-%m-%d %H:%M:%S.%f")
        except (IndexError, ValueError):
            return None
        mine, best = set(), None
        for ln in lines[2:]:
            m = _AUD_TS.match(ln.strip())
            if not m:
                continue
            body = m.group(3)
            pm = re.match(r"new player piid:(\d+) uid/pid:(\d+)/", body)
            if pm and pm.group(2) == uid:
                mine.add(pm.group(1))
            sm = re.match(r"player piid:(\d+) state:started", body)
            if sm and (sm.group(1) in mine or not mine):
                y = yr - (int(m.group(1)[:2]) > now.month)      # a line of a later month is from last year
                ts = datetime.datetime.strptime(f"{y}-{m.group(1)}.{m.group(2)}", "%Y-%m-%d %H:%M:%S.%f")
                t = t_mid - (now - ts).total_seconds()
                if t >= t_pub - 0.05:
                    best = t
        if best is not None:
            return best
        if time.monotonic() > end:
            return None
        time.sleep(0.25)


def install_chime(wav: bytes) -> str:
    """Write the chime to HA www once at startup; returns the URL to publish at wake time."""
    wav = preeq_wav(wav)
    try:
        with open(CHIME_HOST_PATH, "wb") as f:
            f.write(wav)
    except OSError:
        subprocess.run(["docker", "exec", "-i", "homeassistant", "sh", "-c",
                        "cat > /config/www/echo_chime.wav"], input=wav, check=True, timeout=20)
    return f"{HA}/echo_chime.wav?v={len(wav)}"


class VoiceState:
    """Tells the dashboards what the listener is doing (bridge POST /api/voice_state on
    127.0.0.1:5101). A daemon thread sends; the audio path only does a non-blocking put.
    Updates are dropped when the bridge is down or the queue is full; level updates are
    dropped whenever anything is waiting, so state changes go out first."""

    def __init__(self, url=VOICE_URL):
        import queue
        import threading
        self.url = url
        self.q = queue.Queue(maxsize=16)
        self.state = "idle"
        self.fails = 0
        threading.Thread(target=self._run, name="voice-state", daemon=True).start()

    def set(self, state, **kw):
        self.state = state
        if kw.get("text"):
            kw["text"] = NAME.shown(kw["text"])
        self._put(dict(kw, state=state))

    def level(self, value):
        if self.q.empty():
            self._put({"state": self.state, "level": round(min(max(value, 0.0), 1.0), 3)})

    def heartbeat(self):
        self._put({"state": self.state, "heartbeat": True})

    def _put(self, msg):
        try:
            self.q.put_nowait(msg)
        except Exception:
            pass

    def _run(self):
        while True:
            msg = self.q.get()
            try:
                req = urllib.request.Request(self.url, data=json.dumps(msg).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=0.5).read()
                self.fails = 0
            except Exception as e:
                self.fails += 1
                if self.fails in (1, 100) or self.fails % 1000 == 0:
                    log(f"voice state post failed x{self.fails}: {type(e).__name__}")


def level_of(chunk_rms, floor):
    """Chunk RMS -> 0..1 for the on-screen meter (log scale: floor ~0, floor x30 = 1)."""
    if chunk_rms <= floor:
        return 0.0
    return min(1.0, math.log10(chunk_rms / floor) / math.log10(30))


def post_json(url, payload, timeout=4):
    """POST a small JSON body to a local service; the parsed answer."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(100000) or b"{}")


def http_get(url, timeout):
    """GET a local JSON endpoint (the bridge on 127.0.0.1:5100, dogwatch on 127.0.0.1:5180)."""
    return json.loads(urllib.request.urlopen(url, timeout=timeout).read())


async def in_daemon_thread(fn, *args):
    """Run a blocking call in a DAEMON thread and await it. asyncio.to_thread uses the default
    executor, and asyncio.run() waits for its threads on exit: a 20 s long poll then outlived
    systemd's 10 s stop timeout (SIGKILL, 'Failed with result timeout', 2026-11-25). A daemon
    thread never holds the process up; cancelling the await just abandons it."""
    import threading
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def _set(setter, v):
        if not fut.done():
            setter(v)

    def run():
        try:
            r = fn(*args)
        except BaseException as e:      # noqa: BLE001 - handed to the awaiting coroutine
            loop.call_soon_threadsafe(_set, fut.set_exception, e)
        else:
            loop.call_soon_threadsafe(_set, fut.set_result, r)

    threading.Thread(target=run, daemon=True, name="tap-poll").start()
    return await fut


def tap_poll(since, wait):
    """One long poll of the bridge's tap counter: {"seq", "ts", "boot", "now"}."""
    return http_get(f"{TAP_URL}?since={int(since)}&wait={wait:g}", wait + 10)


def ha_music_volume():
    """sensor.echo_show_5_volume_level_music as an int, or None. The token is never logged."""
    try:
        req = urllib.request.Request(HA_API + "/api/states/sensor.echo_show_5_volume_level_music",
                                     headers={"Authorization": "Bearer " + ha_token()})
        return int(float(json.loads(urllib.request.urlopen(req, timeout=4).read())["state"]))
    except Exception:
        return None


def http_json(path, payload, timeout, raw=False):
    req = urllib.request.Request(BRIDGE + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    body = urllib.request.urlopen(req, timeout=timeout).read()
    return body if raw else json.loads(body)


def http_post_url(url, payload, timeout):
    """POST JSON to a full local URL (the bridge's 127.0.0.1-only port) and return the JSON answer."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


# ---------------- Home Assistant conversation ----------------

def ha_token():
    """HA_TOKEN from the environment, else from the private env file. Never printed."""
    tok = os.environ.get("HA_TOKEN", "").strip()
    if tok:
        return tok
    try:
        st = os.stat(HA_ENV_FILE)
        if st.st_mode & 0o077:
            log(f"WARNING: {HA_ENV_FILE} is readable by others; run chmod 600 on it")
        with open(HA_ENV_FILE) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k.strip() == "HA_TOKEN":
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def ha_agent():
    """(agent_id, language) of HA's preferred Assist pipeline; env overrides; safe default."""
    agent, lang = "conversation.home_assistant", "en"
    try:
        with open(HA_PIPELINES) as f:
            d = json.load(f)["data"]
        p = next(x for x in d["items"] if x["id"] == d.get("preferred_item")) if d.get("preferred_item") \
            else d["items"][0]
        agent = p.get("conversation_engine") or agent
        lang = p.get("conversation_language") or p.get("language") or lang
    except Exception:
        pass
    return os.environ.get("ECHO_HA_AGENT", agent), lang


class HAConversation:
    """Sends text to HA's conversation agent (POST /api/conversation/process). Keeps the
    conversation id for 5 minutes so follow-ups ("and the kitchen?") keep context."""

    def __init__(self):
        self.conv_id = None
        self.last = 0.0

    def ask(self, text):
        if re.search(r"\bclaude\b", text, re.I):
            # Home Assistant has an automation that hands "ask claude ..." to the full Claude, which can read files on this
            # computer. The Echo's own Claude path has no tools; these words never take the other one.
            return "error", "no_intent_match", ""
        if not echo_lists.LIGHT and echo_lists.light_request(text):
            return "action_done", "", echo_lists.NO_LIGHT
        tok = ha_token()
        if not tok:
            raise RuntimeError("no HA_TOKEN (see docs/install.md)")
        agent, lang = ha_agent()
        body = {"text": text, "language": lang, "agent_id": agent}
        if self.conv_id and time.monotonic() - self.last < 300:
            body["conversation_id"] = self.conv_id
        req = urllib.request.Request(HA_API + "/api/conversation/process", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + tok})
        res = json.loads(urllib.request.urlopen(req, timeout=HA_TIMEOUT).read())
        self.conv_id, self.last = res.get("conversation_id"), time.monotonic()
        r = res.get("response") or {}
        speech = ((r.get("speech") or {}).get("plain") or {}).get("speech") or ""
        return r.get("response_type", "?"), (r.get("data") or {}).get("code", ""), speech.strip()


# ---------------- Mic sources ----------------

async def run(*cmd, timeout=30):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        raise
    return p.returncode, out.decode(errors="replace").strip()


def spotify_idle_in_front() -> bool:
    """True only when the Spotify app is on screen and known not to be playing. Any doubt (adb failed) is False."""
    focus = _adb_run(["shell", "dumpsys window | grep -m1 mCurrentFocus"])
    if not focus or "com.spotify.music/" not in focus:
        return False
    try:
        s = spotify_echo.session()
    except spotify_echo.SpotifyError:
        return False
    return not (s and s["state"] in (3, 6, 8))   # playing, buffering, connecting


class AdbMic:
    """Keeps `adb exec-out spicap` running; reconnects with backoff."""

    def __init__(self, shift):
        self.shift = shift
        self.proc = None
        self.serial = SERIAL_USB
        self.restarts = 0
        self.samples = 0
        self.started = None
        self.hold = False          # mic guard: stream stopped because another app is in front
        self.guard_task = None
        self.aec = None            # echo canceller, new for every stream (fresh adaptation)
        self.aec_ok = AEC_ON       # turned off for the session if spicap2 is missing

    def guard_pause(self, why):
        """Stop the mic stream now (used right before a heavy app is launched)."""
        if MIC_GUARD:
            self.hold = True
            log(f"mic guard: stream stopped ({why})")
            self.stop()

    async def wait_until_safe(self):
        """Block while another app is in front of WallPanel; the SPI mic path stays idle meanwhile."""
        announced = False
        idle_since, checked = None, 0.0
        while MIC_GUARD:
            if await asyncio.to_thread(wallpanel_front_fast, "no"):
                if announced:
                    log("mic guard: dashboard back in front; resuming the mic stream")
                self.hold = False
                return
            if not announced:
                log("mic guard: another app is in front; mic stream paused")
                announced = True
            now = time.monotonic()
            if SPOTIFY_RETURN_S > 0 and now - checked >= SPOTIFY_CHECK_S:
                checked = now
                if not await asyncio.to_thread(spotify_idle_in_front):
                    idle_since = None
                elif idle_since is None:
                    idle_since = now
                elif now - idle_since >= SPOTIFY_RETURN_S:
                    log("mic guard: Spotify idle on screen; returning to the dashboard")
                    await asyncio.to_thread(ensure_wallpanel_front)
                    try:   # the Spotify app turns auto-rotate back on
                        await asyncio.to_thread(spotify_echo._sh, spotify_echo.LOCK_SH)
                    except spotify_echo.SpotifyError:
                        log("mic guard: could not lock rotation")
                    idle_since = None
            await asyncio.sleep(MIC_GUARD_POLL)

    async def _watch_front(self):
        while True:
            await asyncio.sleep(MIC_GUARD_POLL)
            if not await asyncio.to_thread(wallpanel_front_fast, "yes"):
                self.hold = True
                log("mic guard: another app came to the front; stopping the mic stream")
                self.stop()
                return

    async def pick_device(self):
        while True:
            rc, out = await run("adb", "devices")
            ready = [l.split()[0] for l in out.splitlines()[1:] if l.endswith("\tdevice")]
            for s in (SERIAL_USB, SERIAL_WIFI):
                if s in ready:
                    self.serial = s
                    return
            await run("adb", "connect", SERIAL_WIFI, timeout=10)
            rc, out = await run("adb", "devices")
            if SERIAL_WIFI + "\tdevice" in out:
                self.serial = SERIAL_WIFI
                return
            log("echo not on adb (usb or wifi); waiting")
            await asyncio.sleep(10)

    async def prepare(self):
        await self.pick_device()
        await run("adb", "-s", self.serial, "wait-for-device", timeout=120)
        rc, out = await run("adb", "-s", self.serial, "shell", "id")
        if "uid=0" not in out:
            log("adbd not root; running adb root")
            await run("adb", "-s", self.serial, "root")
            await asyncio.sleep(3)
            await self.pick_device()
            await run("adb", "-s", self.serial, "wait-for-device", timeout=120)
        rc, gate = await run("adb", "-s", self.serial, "shell",
                             "cat /sys/devices/platform/amazon-gating/state; pkill -f echo-mic/spicap")
        if gate.startswith("1"):
            log("WARNING: the Echo's mic mute button is ON (gating state 1)")

    async def chunks(self):
        backoff = 1
        while True:
            try:
                await self.prepare()
                await self.wait_until_safe()
                if self.aec_ok:
                    rc, out = await run("adb", "-s", self.serial, "shell", f"test -x {SPICAP_REF} && echo ok")
                    if "ok" not in out:
                        log(f"echo cancel off: {SPICAP_REF} not on the Echo")
                        self.aec_ok = False
                if self.aec_ok:
                    cmd = f"{SPICAP_REF} {PCM} {RATE} 0 {self.shift} {REF_SHIFT} 2>/dev/null"
                    self.aec = echo_aec.EchoCanceller.create(AEC_BACKEND)
                else:
                    cmd = f"{SPICAP} {PCM} {RATE} 0 {self.shift} 2>/dev/null"
                    self.aec = None
                read_bytes = CHUNK_BYTES * (2 if self.aec else 1)
                self.proc = await asyncio.create_subprocess_exec(
                    "adb", "-s", self.serial, "exec-out", cmd,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                log(f"mic stream up via {self.serial} (gain shift {self.shift}"
                    f"{', echo cancel ' + self.aec.name if self.aec else ''})")
                self.started = self.started or time.monotonic()
                if MIC_GUARD:
                    self.guard_task = asyncio.ensure_future(self._watch_front())
                while True:
                    proc = self.proc      # the mic guard can stop() the stream (proc -> None) between chunks
                    if proc is None:
                        raise ConnectionError("mic stream stopped")
                    data = await asyncio.wait_for(proc.stdout.readexactly(read_bytes), 5)
                    if self.aec:
                        data = self.aec.process_stereo(data)   # 1280 stereo frames -> 1280 clean mono samples
                    self.samples += CHUNK
                    backoff = 1
                    yield data
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError) as e:
                if self.hold:
                    backoff = 1          # a deliberate pause by the mic guard, not a failure
                else:
                    self.restarts += 1
                    log(f"mic stream lost ({type(e).__name__}); restart #{self.restarts} in {backoff}s")
            finally:
                if self.guard_task is not None:
                    self.guard_task.cancel()
                    self.guard_task = None
                if self.aec is not None:
                    self.aec.close()
                    self.aec = None
                self.stop()
            await asyncio.sleep(backoff)
            if not self.hold:
                backoff = min(backoff * 2, 30)

    def stop(self):
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
        self.proc = None


def load_wav_16k(path) -> bytes:
    with wave.open(path) as wf:
        ch, rate, frames = wf.getnchannels(), wf.getframerate(), wf.readframes(wf.getnframes())
        assert wf.getsampwidth() == 2, "need 16-bit wav"
    a = array.array("h", frames)
    if ch > 1:
        a = array.array("h", (sum(a[i:i + ch]) // ch for i in range(0, len(a), ch)))
    if rate != RATE:   # linear-interpolation resample (test input only)
        n = int(len(a) * RATE / rate)
        b = array.array("h", bytes(2 * n))
        for i in range(n):
            x = i * rate / RATE
            j = int(x)
            f = x - j
            b[i] = int(a[j] * (1 - f) + a[min(j + 1, len(a) - 1)] * f)
        a = b
    return a.tobytes()


class InjectMic:
    """Plays a WAV in real time as if it were the mic. It pauses while the listener is
    muted for its own spoken reply (there is no mute after the wake word any more)."""

    def __init__(self, path, listener):
        self.pcm = load_wav_16k(path) + bytes(CHUNK_BYTES * 100)
        self.listener = listener
        self.restarts = 0
        self.samples = 0
        self.started = time.monotonic()

    async def chunks(self):
        pos = 0
        while pos + CHUNK_BYTES <= len(self.pcm):
            if self.listener.muted():
                await asyncio.sleep(CHUNK_S)
                continue
            yield self.pcm[pos:pos + CHUNK_BYTES]
            pos += CHUNK_BYTES
            self.samples += CHUNK
            await asyncio.sleep(CHUNK_S)
        log("inject: end of file")

    def stop(self):
        pass


# ---------------- Listener ----------------

CLAUDE = r"(?:claude|claud|clod|cloud|clawed|clawd|claw|klaud|claudia)"
PREFIX = r"(?:hey |ok |okay |ask |tell )?" + CLAUDE + r"\b[,.!?]*\s*"


NAV_PHRASES = {"open claude": "claude", "show claude": "claude",
               "open spotify": "spotify", "launch spotify": "spotify", "spotify": "spotify",
               "go home": "home", "go back": "home", "home dashboard": "home"}
SPOTIFY = r"(?:spotify|spotifi|spotty fy|spot a fy)"
# "open Spotify" plays it in the background (WallPanel and the mic stay in front). "app" opens
# the Spotify app itself in front instead (old behaviour; the mic guard then stops the mic).
SPOTIFY_OPEN = os.environ.get("ECHO_SPOTIFY_OPEN", "background").lower()
OPEN_SPOTIFY_VIDEO = os.environ.get("ECHO_OPEN_SPOTIFY_VIDEO", "1") != "0"   # 'open Spotify' also shows a video episode's video
ECHO_MUSIC = os.environ.get("ECHO_MUSIC", "1").lower() not in ("0", "off", "false", "no")
MUSIC = r"(?: the)?(?: music| song| track| spotify| playback)?"


def spotify_warm():
    try:
        sh = spotify_echo._api()
        if sh is not None and hasattr(sh, "warm"):
            sh.warm()
    except Exception:
        pass


def music_route(words: str):
    """'pause the music' / 'next song' / 'play some jazz' / "what's playing" -> command or None.
    A bare 'stop' / 'pause' is returned as 'pause?' (Spotify only if it is playing, else HA)."""
    if not ECHO_MUSIC:
        return None
    if re.fullmatch(r"(?:pause|stop)(?: please)?", words):
        return "pause?"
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


def fold_verb(words: str) -> str:
    """'played' -> 'play' on the first word (Qwen3-ASR past-tense verbs; voice_commands.LEAD_VERB_FOLD)."""
    f = getattr(voice_commands, "fold_lead_verb", None) if voice_commands else None
    return f(words) if f else words


def route(text: str):
    """-> (kind, command). kind: claude | spotify | music | home | command | empty | other."""
    t = re.sub(r"^(?:hey |ok )?jarvis\b[,.!?]*\s*", "", text.lower().strip())
    words = fold_verb(" ".join(re.sub(r"[^a-z' ]", " ", t).split()))
    if re.match(r"^(?:show|open)(?: me)?(?: the)? " + SPOTIFY + r" app$", words):
        return "spotify", "app"
    if re.match(r"^(?:(?:open|show|launch|start|play)(?: me)?(?: the)? )?" + SPOTIFY + r"(?: app)?$", words):
        return "spotify", None
    if re.match(r"^(?:open|show)(?: me)? (?:the )?" + CLAUDE + r"\b", words):
        return "claude", None
    if re.match(r"^(?:go home|go back|home dashboard|show home|open home)\b", words):
        return "home", None
    mc = music_route(words.replace("'", " "))
    if mc:
        return "music", mc
    m = re.match(r"^" + PREFIX, t)
    if m:
        rest = re.sub(r"^to\b\s*", "", t[m.end():].strip(" ,.!?"))
        # a bare "Claude" (or "Claw", "Cloud"...) is almost always a clipped "Open Claude"
        return ("command", rest) if rest else ("claude", None)
    if 0 < len(words.split()) <= 3:   # Whisper often mangles short phrases ("No hope." for "Go home.")
        best = difflib.get_close_matches(words, NAV_PHRASES, n=1, cutoff=0.66)
        if best:
            return NAV_PHRASES[best[0]], None
    return "other", None


def split_first(speech: str):
    """-> (first, rest): the first sentence (with the next one if it is very short), and the rest.
    With no sentence break, a clause break (", " or " and "/" but ") is used instead."""
    for pat in (r"[.!?](?=\s+[A-Z0-9\"'])", r",(?=\s)|(?=\s(?:and|but)\s)"):
        for m in re.finditer(pat, speech):
            if m.end() >= SPLIT_FIRST_MIN:
                first, rest = speech[:m.end()].strip(), speech[m.end():].strip()
                if len(rest) >= 20:
                    return first, rest
                break
    return speech, ""


_SENT_END = re.compile(r"[.!?]+[\"')\]]*(?=\s+[\"'(\[]?[A-Z0-9])")


def split_sentences(speech: str):
    """Sentences of speech, cut only at . ! ? followed by a space and a capital or digit, never after a
    known abbreviation ("Dr.", "e.g.", "U.S.") or a lone initial ("J."). Decimals and URLs have no space
    after their dots, so they are never cut. A sentence shorter than SPLIT_FIRST_MIN joins the next
    one; a last one shorter than STREAM_LAST_MIN joins the one before."""
    out, start = [], 0
    for m in _SENT_END.finditer(speech):
        if speech[m.start()] == ".":
            word = re.search(r"([A-Za-z.]+)$", speech[start:m.start()])
            w = word.group(1).replace(".", "").lower() if word else ""
            if w in ABBREVS or (len(w) == 1 and w.isalpha()):
                continue
        out.append(speech[start:m.end()].strip())
        start = m.end()
    out.append(speech[start:].strip())
    out = [x for x in out if x]
    merged = []
    for x in out:
        if merged and len(merged[-1]) < SPLIT_FIRST_MIN:
            merged[-1] += " " + x
        else:
            merged.append(x)
    if len(merged) > 1 and len(merged[-1]) < STREAM_LAST_MIN:
        last = merged.pop()
        merged[-1] += " " + last
    return merged


def plan_parts(speech: str, grow=None):
    """The parts a reply is spoken in (TTS_STREAM). One sentence -> the old split_first (a clause break
    if it is long), else part one is the first sentence and each later part takes whole sentences up
    to grow x the previous part's length (at least one sentence)."""
    if not SPLIT_MIN_CHARS or len(speech) < SPLIT_MIN_CHARS:
        return [speech]
    sents = split_sentences(speech)
    if len(sents) < 2:
        first, rest = split_first(speech)
        return [first, rest] if rest else [speech]
    grow = STREAM_GROW if grow is None else grow
    parts, cur = [sents[0]], ""
    for x in sents[1:]:
        if cur and len(cur) + 1 + len(x) > grow * len(parts[-1]):
            parts.append(cur)
            cur = x
        else:
            cur = f"{cur} {x}" if cur else x
    parts.append(cur)
    return parts


def wav_edges(wav: bytes, thr=300):
    """(leading, trailing) silence of a 16-bit mono WAV, in seconds (10 ms blocks)."""
    try:
        rate = struct.unpack("<I", wav[24:28])[0]
        a = array.array("h", wav[44:44 + (len(wav) - 44) // 2 * 2])
        b = max(1, rate // 100)
        loud = [i for i in range(0, len(a), b) if max(map(abs, a[i:i + b])) > thr]
        if not loud:
            return 0.0, 0.0
        return loud[0] / rate, max(0, len(a) - loud[-1] - b) / rate
    except Exception:
        return 0.0, 0.0


_NUMBERY = re.compile(r"\d|\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
                      r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|"
                      r"fifty|sixty|seventy|eighty|ninety|hundred|percent|degrees?|half)\b")
_SETTERS = {"set", "change", "make", "put", "adjust", "increase", "decrease", "raise", "lower", "bump"}
_DANGLING = {"the", "a", "an", "to", "of", "in", "at", "for", "and", "or", "but", "with", "my", "your",
             "is", "are", "was", "what's", "whats", "what", "turn", "from", "by", "into", "about", "than",
             "like", "some", "this", "that", "please", "how", "set", "it's", "its", "there"}

# A command cut off at a word that needs more ("Can you play some ...") waits longer for the rest instead of
# ending at VAD_SILENCE. ECHO_DANGLE_S=0 turns this off. "please", "this", "that" and "there" can end a finished command.
DANGLE_S = float(os.environ.get("ECHO_DANGLE_S", "2.0"))
_DANGLE_END = (_DANGLING - {"please", "this", "that", "there", "it's", "its"}) | {"play"}


def dangling_tail(text: str) -> bool:
    """True when the transcript stops at a word that needs more after it ("... play some", "... turn the")."""
    t = strip_ack(text) if ACK_TEXT else text
    words = re.sub(r"[^a-z0-9' ]", " ", t.lower().replace("\u2019", "'")).split()
    return bool(words) and words[-1] in _DANGLE_END


# "Play some" / "Can you play a" with nothing after it: ask what, and take the next sentence as the answer.
# ECHO_PLAY_ASK=off turns this off.
PLAY_ASK = os.environ.get("ECHO_PLAY_ASK", "on").lower() not in ("0", "off", "false", "no")
PLAY_ASK_S = 12.0
_BARE_PLAY = re.compile(r"^(?:(?:hey |ok )?jarvis[,.!?]*\s*)?(?:(?:can|could|will|would) you )?(?:please )?(?:play|put on)(?: me)?"
                        r"(?: (?:some|a|an|the|something|anything|my))?[.?!,\s]*$", re.I)
_PLAY_NO = re.compile(r"^(?:no|nope|never ?mind|nothing|cancel|stop|forget it)\b", re.I)


def bare_play(text: str) -> bool:
    t = strip_ack(text) if ACK_TEXT else text
    return bool(_BARE_PLAY.match(t.strip().replace("\u2019", "'")))


def sounds_complete(text: str) -> bool:
    """A Home Assistant question that sounds finished: the speech model closed it with . ? or !, it has
    3+ words, no numbers (a number may still be coming: "set it to ... 70", "to" heard as "2"), it does
    not start with a setter verb, and its last word is not one that needs more ("the", "to", "in" ...).
    Used only after GENERAL_QUIET of quiet; complete_command() phrases end sooner.
    "Play <something>." for Spotify is judged the same way."""
    if ACK_TEXT:
        text = strip_ack(text)
    t = text.strip()
    if not t or t[-1] not in ".?!" or t.endswith(".."):
        return False
    t = re.sub(r"^(?:hey |ok )?jarvis\b[,.!?]*\s*", "", t.lower().replace("’", "'"))
    words = re.sub(r"[^a-z0-9' ]", " ", t).split()
    if len(words) < 3 or _NUMBERY.search(t) or words[0] in _SETTERS or words[-1] in _DANGLING:
        return False
    kind, cmd = route(text)
    return kind == "other" or (kind == "music" and str(cmd).startswith("play:"))


def complete_command(text: str) -> bool:
    """True when a transcript is a finished short command, so the listener may end the
    command early: navigation, or one of COMPLETE_PHRASES exactly. "Claude ..." questions and
    everything else wait the full VAD_SILENCE (a guess from the last word cut "What's the ...
    temperature upstairs" and "Set the thermostat to ... 70" in tests, as "the" can come out
    "they" and "to" as "2")."""
    if ACK_TEXT:
        text = strip_ack(text)
    t = text.strip()
    if not t or t.endswith(".."):
        return False
    t = re.sub(r"^(?:hey |ok )?jarvis\b[,.!?]*\s*", "", t.lower())
    words = fold_verb(" ".join(re.sub(r"[^a-z0-9' ]", " ", t.replace("’", "'")).split()))
    # navigation by its exact patterns only (not route()'s fuzzy match of short phrases)
    if re.fullmatch(r"(?:open|show)(?: me)? (?:the )?(?:" + CLAUDE + r"|clog|clogged|clod)(?: dashboard)?", words):
        return True     # "Open clog." is how Parakeet often hears "Open Claude" (log 2026-11-21/22)
    # a verb is required: a bare "Spotify" may be the start of "Spotify, play ..."
    if re.fullmatch(r"(?:open|show|launch|start)(?: me)?(?: the)? " + SPOTIFY + r"(?: app)?", words):
        return True
    if re.fullmatch(r"go home|go back|home dashboard|show home|open home", words):
        return True
    mr = music_route(words.replace("'", " "))
    if mr in ("pause", "pause?", "resume", "next", "previous", "now"):
        return True   # short music commands
    if mr and mr.startswith("play:") and re.search(r" (?:on|from) " + SPOTIFY + r"$", words):
        return True   # "play X on Spotify": "on Spotify" closes it; a bare "play X" uses sounds_complete()
    return route(text)[0] == "other" and words in COMPLETE_PHRASES


class Listener:
    reminders = None   # echo_reminders.ReminderManager once __init__ ran
    lists = None       # echo_lists.Lists once __init__ ran
    tv_hush = None     # echo_tv_hush.TVHush once __init__ ran
    msg_rec = None     # a voice message is being recorded: {"to", "until"}
    note_until = 0.0   # "What should the note say?" was asked: the next words are the note, until this time
    note_to = ""       # ... and who it is for, if they said
    want_audio = False  # capture() keeps the audio of this command in last_cmd_pcm
    last_cmd_pcm = None
    guide_prompt = None  # a painting question, sent on to the AI path
    ears = None        # echo_ears.Ears once run() made it
    loud = None        # echo_loud.Guard once __init__ ran
    msgbox = None      # echo_messages.Box once __init__ ran
    say_gen = 0        # bumped by every say() and stop_speaking(): cancels a streamed reply
    barged = False     # the reply was just cut by the wake word or a tap: no follow-up window
    bq = None          # audio kept while the Echo speaks, for the barge-in listener
    timers = None   # echo_timers.TimerManager once __init__ ran (class default: tests build a Listener without __init__)
    tier = None     # echo_local_tier.Tier, built on first use (see local_tier()); tests may set a stub
    cooking = None  # cooking_mod.Cooking once __init__ ran with ECHO_COOKING on (class default for tests)
    art = None      # art_idle.ArtIdle once __init__ ran with ECHO_ART on (class default for tests)
    fu = None       # echo_followup.FollowUp, built on first use (see followup())
    wake_meta = None      # echo_wakelog: levels and context of the current wake (no audio), written after the turn
    det_score = None      # echo_wakelog: score fields of the last Detection event (patched wake container)
    wake_whole = ()       # like wake_ring, but long enough for the whole "Hey Jarvis": capture() takes it (memory only)
    gate_pcm = None       # wake STT gate: the ~1.6 s of mic audio before this wake (memory only, dropped after the check)
    last_tts_end = None   # monotonic time the Echo's last reply ended (for the wake log's since_tts_s)
    in_followup = False   # a follow-up window is listening (a tap then starts a tap session)
    caption = ""    # the reply being spoken, sent as the overlay's caption (ECHO_REPLY_CAPTION)
    confirm = None  # (asker, monotonic deadline): a yes/no question waits for an answer ('cook' / 'spotify')

    def pending_confirm(self):
        """'cook' / 'spotify' while the yes/no question just asked waits (CONFIRM_S), else None."""
        c = self.confirm
        if c and time.monotonic() < c[1]:
            return c[0]
        self.confirm = None
        return None

    def after_question(self, route, reply):
        """Arm the yes/no wait after a reply that asked one of the two yes/no questions the listener has:
        cooking's 'Stop cooking? N timers are still running.' and Spotify's 'Did you mean A, or B?'."""
        kind = None
        if route == "cook:cook.stop" and self.cooking is not None and getattr(self.cooking, "pending", None):
            kind = "cook"
        elif route == "music" and ECHO_MUSIC and "?" in (reply or "") and spotify_echo.pending() == "question":
            kind = "spotify"
        if kind and CONFIRM_S > 0:
            self.confirm = (kind, time.monotonic() + CONFIRM_S)
            log(f"confirm: waiting {CONFIRM_S:g} s for yes / no ({kind})")

    def confirm_answer(self, pend, text):
        """A short answer to the waiting question -> 'yes' / 'no' (what the asker's own parser takes), else text.
        Cooking's own words ('stop it', 'keep cooking', 'cancel') stay as they are."""
        if pend == "cook":
            t = cooking_mod.norm(text)
            if cooking_mod.YES_RE.match(t) or cooking_mod.NO_RE.match(t) or cooking_mod.STOP_RE.match(t):
                return text
        ci, _ = voice_commands.match(text, {"pending_confirm": pend})
        if ci in ("confirm.yes", "confirm.no"):
            ans = "yes" if ci == "confirm.yes" else "no"
            log(f"confirm ({pend}): {T(text)!r} -> {ans}")
            return ans
        return text

    def followup(self):
        """The follow-up window's state, or None (ECHO_FOLLOWUP=off, ECHO_FOLLOWUP_S=0, import failed). Also counts
        error states (vs.err_n) so a window never opens after an error that was then spoken."""
        if self.fu is None and FOLLOWUP:
            vs, orig = self.vs, self.vs.set

            def set_state(state, **kw):
                if state == "error":
                    vs.err_n = getattr(vs, "err_n", 0) + 1
                return orig(state, **kw)
            vs.set = set_state
            self.fu = echo_followup.FollowUp(log=log, music_playing=spotify_echo.playing if ECHO_MUSIC else None)
        return self.fu

    def __init__(self, args):
        self.args = args
        self.mute_until = 0.0
        self.say_gen = 0          # bumped by every say() and stop_speaking(): cancels a streamed reply
        self.floor = collections.deque(maxlen=40)   # recent chunk RMS while idle (3.2 s)
        self.floor_meds = collections.deque(maxlen=200)   # one noise floor every 3.2 s (~10 min)
        self._floor_n = 0
        self.chime_url = None
        self.chime_len = 0.0
        self.wake_ring = []       # last PREROLL_CHUNKS (time, chunk) fed to the wake model
        self.t_wake = 0.0
        self.t_voice_end = None   # monotonic time of the last loud chunk of the last command
        self.detections = 0
        self.vs = VoiceState()
        self.last_chunk = 0.0     # monotonic time of the last mic chunk (for the heartbeat)
        self.wake_ok = False
        self.ha = HAConversation()
        self.lat = {}             # per-command stage times, logged as one "latency:" line
        self.tts_cache = collections.OrderedDict()   # spoken text -> WAV (short replies only)
        self.tts_dir = None       # disk cache folder for the current voice (set by prewarm())
        self.clock_cache = {}     # TTS_CLOCK: the next minute's time and today's date, ready to play
        self.onset_watch = None   # monotonic publish time while we look for the reply in the mic
        self.onset_at = None      # when the Echo's reply was first heard in its own mic
        self.last_said = ""       # for "say that again"
        self.ack_skipped = False  # this command's ack was not played (ACK_SKIP_TALKING)
        self.ack_pending = False  # ACK_HOLD: the ack is waiting to see whether speech has already started
        self.tap_at = None        # TAP: monotonic time of a screen tap not served yet
        self.tap_evt = asyncio.Event()
        self.in_capture = False   # TAP: a command is being heard now (a tap then is ignored)
        self.via_tap = False      # this session was started by a tap, not the wake word
        self.start_wait = VAD_START_WAIT
        self.timers = None        # ECHO_TIMERS: echo_timers.TimerManager (named timers + music sleep timer)
        if TIMERS:
            def _serial():
                return getattr(getattr(self, "mic", None), "serial", None)
            self.timer_duck = media_duck.MediaDuck(log=log)   # its own pause/resume state: the wake word's default() duck is not disturbed
            self.timers = echo_timers.TimerManager(
                speak=self._timer_say, busy=self._timer_busy, log=log,
                pause_music=lambda: asyncio.to_thread(spotify_echo.pause),
                duck_start=lambda: self.timer_duck.on_wake(_serial()),    # pause music for the alert, as the wake word does
                duck_end=lambda: self.timer_duck.on_done(None, _serial()))  # resume only if we paused
        self.reminders = None     # ECHO_REMINDERS: echo_reminders.ReminderManager (spoken reminders; same alert machinery as timers)
        if REMINDERS:
            def _rserial():
                return getattr(getattr(self, "mic", None), "serial", None)
            self.reminder_duck = media_duck.MediaDuck(log=log)
            self.reminders = echo_reminders.ReminderManager(
                speak=self._timer_say, busy=self._timer_busy, log=log,
                duck_start=lambda: self.reminder_duck.on_wake(_rserial()),
                duck_end=lambda: self.reminder_duck.on_done(None, _rserial()))
        self.lists = echo_lists.Lists(echo_lists.HAClient(HA_API, ha_token), log=log) if (LISTS or SCENES) else None
        self.tv_hush = echo_tv_hush.TVHush(log=log)
        self.msgbox = echo_messages.Box()
        self.msg_rec = None          # a voice message is being recorded: {'to', 'until'}
        self.want_audio = False      # capture() keeps the audio of this command in last_cmd_pcm (memory only)
        self.last_cmd_pcm = None
        self.guide_prompt = None     # a painting question, sent on to the AI path
        self.ears = None             # echo_ears.Ears, created in run()
        self._tv_on_state, self._tv_on_at = True, 0.0
        self.loud = echo_loud.Guard(press=self._tv_volume, tv_on=self._tv_is_on, floor=lambda: 50.0, log=log)
        self.tv = echo_tv.TV(echo_lists.HAClient(HA_API, ha_token, timeout=12), log=log, verify=echo_tv.verify_enabled(),
                             screen=echo_tv.echo_tv_screen.Screen(log=log) if echo_tv.echo_tv_screen.enabled() else None) if TVCTL else None  # ECHO_TV_VERIFY (default on): confirm on, WoL fallback
        self.agenda = echo_calendar.Agenda(HA_API, ha_token, log=log) if AGENDA else None   # ECHO_AGENDA: calendar.family via HA
        self.cooking = None       # ECHO_COOKING: cooking_mod.Cooking (recipe steps; the page is www/cooking.html)
        if COOKING:
            self.cooking = cooking_mod.Cooking(
                timers=self.timers, say=self.say, busy=self._timer_busy, log=log,
                open_page=lambda: self.go_page(COOK_URL, "cooking"),
                close_page=lambda: self.go_page(HOME_URL, "home"))
        self.art = None           # ECHO_ART: art_idle.ArtIdle (idle paintings page; the page is www/art.html)
        if ART_CFG["enabled"]:
            self.art = art_idle.ArtIdle(show=self._art_show, home=self._art_home, busy=self._art_busy, music=self._art_music,
                                        page=self._art_page, log=log, idle_min=ART_CFG["idle_min"], hours=ART_CFG["hours"],
                                        blocking=in_daemon_thread)   # adb probes never hold a SIGTERM (stabilize 11-25)

    async def _art_show(self):
        await self.go_page(ART_URL, "art")

    async def _art_home(self):
        try:
            await in_daemon_thread(wallpanel_pages)   # refreshes ART_TITLE: the painting this wake is leaving
        except Exception:
            pass
        await self.go_page(HOME_URL, "home")
        echo_memory.default().on_home()

    def _art_busy(self):
        """Why the Echo is not idle right now (cheap, in-process), or None."""
        if self.in_capture or self.tap_at is not None or self.muted() or self.vs.state in ("listening", "thinking", "speaking"):
            return "command"
        if self.timers is not None and self.timers.ringing():
            return "timer ringing"
        if self.reminders is not None and self.reminders.ringing():
            return "reminder ringing"
        if self.cooking is not None and self.cooking.active():
            return "cooking"
        return None

    def _art_music(self):
        return bool(ECHO_MUSIC) and bool(spotify_echo.playing())

    def _art_page(self):
        """'home' (only the home dashboard visible), 'art', 'other' (Claude dashboard, cooking page, another app in front), None (unreadable)."""
        pages = wallpanel_pages()
        if pages is None:
            return None
        names = [u.rstrip("/").rsplit("/", 1)[-1].split("?")[0] for u in pages]
        if "art.html" in names and wallpanel_resumed():
            return "art"
        if names and all(n == "dashboard.html" for n in names) and wallpanel_resumed():
            return "home"
        return "other"

    async def cooking_hook(self, text, vi):
        """Cooking phrases first while a recipe is open ('next' is the next step, not the next song), plus
        'start cooking X' at any time. True if cooking mode answered."""
        ck = self.cooking
        if ck is None:
            return False
        kind, rest = route(text)
        if ck.active() and kind == "spotify":       # 'open Spotify' while cooking: music only, the recipe stays
            self.lat["route"] = "cook:spotify"
            if rest == "app":
                return await self.say("Not while cooking. Say stop cooking first.") or True
            await self.music(text, "resume")
            return True
        hit = ck.match(text, vi=vi, claude_q=rest if kind == "command" else None,
                       ctx=self.timers.ctx() if self.timers is not None else None)
        if hit is None:
            return False
        intent, args = hit
        self.lat["route"] = "cook:" + intent
        log(f"route=cooking {intent} {T(args)}")
        self.vs.set("thinking", text=text, hint="Cooking")
        reply = await ck.handle(intent, args, text)
        if reply:
            await self.say(reply, cache=intent in ("cook.no_video", "cook.what"))
            self.after_question(self.lat["route"], reply)   # "Stop cooking? ..." waits for yes / no
        return True

    async def kitchen_push(self, post=None, every=0.5, beat=20.0):
        """Send the cooking page's state to the bridge when it changes (and a heartbeat every `beat` s)."""
        post = post or (lambda body: http_post_url(KITCHEN_POST_URL, body, 3))
        last, last_t, fails = None, 0.0, 0
        while True:
            try:
                st = self.cooking.page_state()
                key = json.dumps(st, sort_keys=True)
                if key != last or time.monotonic() - last_t > beat:
                    await in_daemon_thread(post, {"state": st})
                    if fails:
                        log(f"kitchen state: bridge reachable again after {fails} failures")
                    last, last_t, fails = key, time.monotonic(), 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                if fails == 1 or fails % 120 == 0:
                    log(f"kitchen state: {type(e).__name__}: {e} (is claude_bridge up with /api/kitchen?)")
                last = None
            await asyncio.sleep(every)

    async def kitchen_cmd_watch(self, poll=None):
        """Long-poll the cooking page's touch bar (bridge /api/kitchen_cmd); like tap_watch, the first answer
        and a bridge restart only set the baseline, and a command older than TAP_FRESH s is skipped."""
        poll = poll or (lambda since, wait: http_get(f"{KITCHEN_CMD_URL}?since={int(since)}&wait={wait:g}",
                                                     wait + 10))
        seq = boot = None
        fails = 0
        while True:
            try:
                d = await in_daemon_thread(poll, -1 if seq is None else seq, 20)
                if not isinstance(d.get("seq"), int):
                    raise ValueError("bad answer")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                if fails == 1 or fails % 60 == 0:
                    log(f"kitchen buttons: {type(e).__name__}: {e} (retrying every 5 s)")
                await asyncio.sleep(5)
                continue
            fails = 0
            if seq is not None and d.get("boot") == boot:
                for c in d.get("cmds") or []:
                    if c.get("seq", 0) <= seq:
                        continue
                    age = float(d.get("now", 0) or 0) - float(c.get("ts", 0) or 0)
                    if age > TAP_FRESH:
                        log(f"kitchen button {c.get('cmd')} skipped: {age:.0f}s old")
                        continue
                    await self.kitchen_button(c.get("cmd"))
            seq, boot = d["seq"], d.get("boot")

    async def kitchen_button(self, cmd):
        """One touch-bar press. The screen changes at once; the step is spoken unless a command is being
        heard or answered (then the screen is the answer)."""
        if self.cooking is None:
            return
        log(f"kitchen button: {cmd}")
        try:
            reply = await self.cooking.button(cmd)
        except Exception as e:
            log(f"kitchen button {cmd} failed: {type(e).__name__}: {e}")
            return
        speak = COOK_BUTTON_SPEECH == "all" or (COOK_BUTTON_SPEECH == "repeat" and cmd == "repeat")
        if reply and speak and not self._timer_busy():
            await self.say(reply)
            delay = max(0.5, self.mute_until - time.monotonic()) + 0.3   # no command: back to idle when it ends
            asyncio.get_running_loop().call_later(delay, lambda: self.vs.set("idle")
                                                  if self.vs.state == "speaking" and not self.in_capture else None)

    def command_over(self, text, serial=None):
        """Give back what the wake word paused. A reply that was cut is followed by the next command at once: hold it until that
        one is over, or the music would come back in the middle of it, or not at all."""
        duck, hush = media_duck.default(), self.tv_hush
        if TAP and self.barged and self.tap_at is not None:
            duck.on_hold(text)
            if hush is not None:
                hush.on_hold(text)
            return
        duck.on_done(text, serial)   # resume only if we paused
        if hush is not None:
            hush.on_done(text)
        if self.timers is not None:
            self.timers.release()   # a timer alert paused the music: back on now the command is over
        if self.reminders is not None:
            self.reminders.release()
        echo_memory.default().on_done()   # re-slim if Spotify is back in front (3 s later)
        self.vs.set("idle")

    def _timer_busy(self):
        """A timer alert waits while a command is heard or answered (it plays after, never over it)."""
        return bool(self.in_capture or self.tap_at is not None or self.muted()
                    or self.vs.state in ("listening", "thinking"))

    async def _timer_say(self, text):
        log(f"timer alert: {T(text)}")
        if self.art is not None:
            await self.art.activity("alert")   # art mode: the dashboard comes back before the alert is spoken
        await self.say(text)
        delay = max(0.5, self.mute_until - time.monotonic()) + 0.3   # the alert is no command: back to idle when it ends
        asyncio.get_running_loop().call_later(delay, lambda: self.vs.set("idle")
                                              if self.vs.state == "speaking" and not self.in_capture else None)

    def on_tap(self, now=None):
        """A tap on the dashboard's Talk button. Returns True if it will start a session."""
        now = time.monotonic() if now is None else now
        if self.timers is not None and self.timers.ringing():
            self.timers.ack(release=False)      # tapping Talk silences a ringing timer (the tap itself still starts a session)
        if self.reminders is not None and self.reminders.ringing():
            self.reminders.ack(release=False)   # same for a ringing reminder
        if self.art is not None:
            self.art.note_activity("tap")       # a tap on the dashboard restarts the idle-art wait
        if self.in_capture and not self.in_followup:   # during a follow-up window a tap starts today's tap session
            log("tap ignored: already listening")
            return False
        if time.monotonic() < self.mute_until and not intercom_muted():
            self.interrupt()     # a tap while Jarvis speaks cuts the reply and starts listening
        self.tap_at = now
        self.tap_evt.set()
        log("tap on the screen" + (" (kept until the reply ends)" if self.muted() else ""))
        return True

    def interrupt(self):
        """Cut the reply now: parts not yet published are dropped, the sound playing is replaced by silence, the mic is open."""
        self.barged = True
        self.stop_speaking()
        self.mute_until = 0.0
        threading.Thread(target=stop_playback, daemon=True, name="stop-playback").start()

    def do_barge(self):
        log("BARGE-IN: the wake word while the Echo was speaking; the reply is cut and Jarvis listens")
        self.interrupt()
        self.on_tap()      # the same session as a tap on Talk (no wake word needed); also silences a ringing timer

    async def barge_watch(self):
        """While the Echo speaks (and only then), listen for the wake word in the cleaned mic audio."""
        while True:
            try:
                if echo_barge.ready(time.monotonic(), self.mute_until, intercom_muted(), self.in_capture, BARGE):
                    await self.barge_session()
                else:
                    await asyncio.sleep(0.12)
            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionError, asyncio.TimeoutError, EOFError) as e:
                log(f"barge-in: wake service error {type(e).__name__}; retry in 5 s")
                await asyncio.sleep(5)
            except Exception as e:
                log(f"barge-in: {type(e).__name__}: {e}")
                await asyncio.sleep(2)

    async def barge_session(self):
        while not self.bq.empty():
            self.bq.get_nowait()            # nothing from before this reply
        r, w = await asyncio.wait_for(asyncio.open_connection(*WAKE), 5)
        det = None
        try:
            await wy_send(w, "detect", {"names": wake_names(self.args)})
            await wy_send(w, "audio-start", AUDIO_FMT)
            det = asyncio.ensure_future(self._read_detection(r))
            ring = collections.deque(maxlen=echo_wakegate.ring_chunks(CHUNK_S) if echo_wakegate is not None else 20)
            fed = 0
            while not det.done() and echo_barge.ready(time.monotonic(), self.mute_until, intercom_muted(), self.in_capture, BARGE):
                try:
                    _t, chunk = await asyncio.wait_for(self.bq.get(), 0.3)
                except asyncio.TimeoutError:
                    continue
                ring.append(chunk)
                await wy_send(w, "audio-chunk", dict(AUDIO_FMT, timestamp=int(fed * 1000 / RATE)), chunk)
                fed += CHUNK
            if not det.done():
                return                      # the reply ended without the wake word
            if echo_wakegate is not None and WAKEGATE == "on":
                match, ms = await echo_wakegate.check(b"".join(ring), transcribe)
                if match is False:
                    log(f"barge-in: a wake detection, rejected by the gate ({ms} ms)")
                    return
            if not echo_barge.ready(time.monotonic(), self.mute_until, intercom_muted(), self.in_capture, BARGE):
                return                      # the reply ended while the gate was checking: an ordinary wake will follow
            self.do_barge()
        finally:
            if det and not det.done():
                det.cancel()
            w.close()

    def take_tap(self, now=None) -> bool:
        """Consume the pending tap; True if there was one and it is not stale."""
        now = time.monotonic() if now is None else now
        t, self.tap_at = self.tap_at, None
        self.tap_evt.clear()
        if t is None:
            return False
        if now - t > TAP_MAX_AGE:
            log(f"tap dropped: {now - t:.0f}s old")
            return False
        return True

    async def tap_watch(self, poll=None):
        """Long-poll the bridge's tap counter; each new tap calls on_tap(). The first answer (and a
        bridge restart, seen as a new boot id) only sets the baseline, so old taps never fire."""
        poll = poll or tap_poll
        seq = boot = None
        fails = 0
        while True:
            try:
                d = await in_daemon_thread(poll, -1 if seq is None else seq, 20)
                if not isinstance(d.get("seq"), int):
                    raise ValueError("bad answer")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                if fails == 1 or fails % 60 == 0:
                    log(f"tap watch: {type(e).__name__}: {e} (retrying every 5 s; "
                        f"is claude_bridge up with /api/voice_tap?)")
                await asyncio.sleep(5)
                continue
            if fails:
                log(f"tap watch: bridge reachable again after {fails} failed polls")
                fails = 0
            s = d["seq"]
            if seq is not None and d.get("boot") == boot and s != seq:
                age = float(d.get("now", 0) or 0) - float(d.get("ts", 0) or 0)
                if age <= TAP_FRESH:
                    self.on_tap()
                else:
                    log(f"tap skipped: taken by the bridge {age:.0f}s ago")
            seq, boot = s, d.get("boot")

    def muted(self):
        return time.monotonic() < self.mute_until or intercom_muted()

    def publish_ack(self):
        url = self.chime_url
        asyncio.get_running_loop().run_in_executor(None, lambda: mqtt_publish(TOPIC, json.dumps({"audio": url})))

    def ack_wanted(self) -> bool:
        """False when the wake word ran straight into more speech (the last chunk before the
        detection is loud), so a "Yes?" now would only talk over the command (ACK_SKIP_TALKING)."""
        if not ACK_SKIP_TALKING or not self.wake_ring:
            return True
        return rms(self.wake_ring[-1][1]) <= self.noise_floor() * 2.5

    def noise_floor(self):
        return max(sorted(self.floor)[len(self.floor) // 2] if self.floor else 100.0, 40.0)

    def quiet_floor(self):
        """The room without music: a low percentile of the last ~10 min of noise floors."""
        if len(self.floor_meds) < 5:
            return 150.0
        return max(sorted(self.floor_meds)[len(self.floor_meds) // 5], 40.0)

    async def speak_wav(self, wav, show=True, probe=None):
        """Publish wav. show: the first part of a reply (state "speaking", latency probe). probe: watch
        the Echo's audio log for its start (default: same as show)."""
        probe = show if probe is None else probe
        t0 = time.monotonic()
        secs = await asyncio.to_thread(play_wav, wav)
        if show:   # WallPanel starts the sound 0.1-0.4 s after the MQTT message (PLAY_DELAY is the mute's upper bound)
            cap = self.caption if REPLY_CAPTION else ""   # the overlay shows the reply as a small caption
            asyncio.get_running_loop().call_later(SPEAKING_DELAY, lambda: self.vs.set("speaking", hint=cap)
                                                  if cap else self.vs.set("speaking"))
        now = time.monotonic()
        self.mute_until = now + PLAY_DELAY + secs + COOLDOWN
        self.last_tts_end = now + PLAY_DELAY + secs
        self.onset_at, self.onset_watch = None, now    # pump() notes when the reply is heard in the mic
        self.play_probe = asyncio.ensure_future(asyncio.to_thread(echo_play_started, now)) if probe else None
        if show:
            self.play_probe.add_done_callback(self._note_play)
        if "publish_ms" not in self.lat:
            self.lat["publish_ms"] = (now - t0) * 1000
            self.lat["t_pub"] = now
            if self.t_voice_end:
                self.lat["t_voice_end"] = self.t_voice_end
        since = f"; reply published {now - self.t_voice_end:.2f}s after end of speech" if self.t_voice_end else ""
        self.t_voice_end = None
        log(f"echo speaking {secs:.2f}s; mic muted for {self.mute_until - now:.2f}s{since}")
        return secs

    async def tts(self, speech, cache=True):
        """Kokoro WAV for speech: cache (memory, then disk), then bridge /api/tts, then direct Wyoming."""
        wav = self.tts_cache.get(speech)
        if wav is not None:
            self.tts_cache.move_to_end(speech)
            return wav, True
        wav = self.clock_cache.get(speech)
        if wav is not None:
            return wav, True
        cacheable = cache and len(speech) <= TTS_CACHE_CHARS
        path = self._tts_path(speech) if cacheable else None
        if path:
            try:
                with open(path, "rb") as f:
                    wav = f.read()
                if wav[:4] == b"RIFF" and len(wav) > 44:
                    os.utime(path)            # LRU by mtime
                    self._mem_cache(speech, wav)
                    return wav, True
            except OSError:
                pass
        try:
            wav = await asyncio.to_thread(http_json, "/api/tts", {"text": speech}, 30, True)
        except Exception as e:
            log(f"bridge tts failed ({e}); using Kokoro directly")
            wav = await synthesize(speech)
        if cacheable:
            self._mem_cache(speech, wav)
            if path:
                await asyncio.to_thread(self._disk_put, path, wav)
        return wav, False

    def _mem_cache(self, speech, wav):
        self.tts_cache[speech] = wav
        while len(self.tts_cache) > TTS_CACHE_MAX:
            self.tts_cache.popitem(last=False)

    def _tts_path(self, speech):
        if not self.tts_dir:
            return None
        import hashlib
        return os.path.join(self.tts_dir, hashlib.sha1(speech.encode()).hexdigest() + ".wav")

    def _disk_put(self, path, wav):
        try:
            tmp = path + f".tmp{os.getpid()}"
            with open(tmp, "wb") as f:
                f.write(wav)
            os.replace(tmp, path)
            names = [n for n in os.listdir(self.tts_dir) if n.endswith(".wav")]
            if len(names) > TTS_DISK_MAX:
                names.sort(key=lambda n: os.stat(os.path.join(self.tts_dir, n)).st_mtime)
                for n in names[:len(names) - TTS_DISK_MAX]:
                    os.unlink(os.path.join(self.tts_dir, n))
        except OSError as e:
            log(f"tts disk cache write failed: {type(e).__name__}")

    async def tts_voice_dir(self):
        """The disk cache folder for the voice the TTS server describes now (None = no disk cache)."""
        if not TTS_DISK_CACHE:
            return None
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(*TTS), 5)
            try:
                await wy_send(w, "describe")
                t, d, _ = await asyncio.wait_for(wy_recv(r), 10)
            finally:
                w.close()
            progs = d.get("tts") or []
            tag = "|".join(f"{p.get('name')}:{p.get('version')}:" +
                           ",".join(v.get("name", "") for v in p.get("voices") or []) for p in progs)
        except Exception as e:
            log(f"tts disk cache off: describe failed ({type(e).__name__})")
            return None
        if not tag:
            return None
        import hashlib
        path = os.path.join(TTS_DISK_CACHE, hashlib.sha1(tag.encode()).hexdigest()[:16])
        try:
            os.makedirs(path, mode=0o700, exist_ok=True)
            os.chmod(TTS_DISK_CACHE, 0o700)
        except OSError as e:
            log(f"tts disk cache off: {type(e).__name__}")
            return None
        return path

    async def clock_prerender(self):
        """TTS_CLOCK: at :40 of every minute, while idle, synthesize the next minute's HA time answer
        (and today's date once a day); keep only those few."""
        while True:
            now = time.time()
            await asyncio.sleep(60 - (now % 60) + 40 if now % 60 >= 40 else 40 - now % 60)
            if self.vs.state != "idle" or time.monotonic() - self.t_wake < 10:
                continue
            nxt = time.localtime(time.time() + 30)
            want = [ha_time_text(nxt), ha_date_text(nxt)]
            for text in want:
                if text in self.clock_cache:
                    continue
                try:
                    wav = await asyncio.to_thread(http_json, "/api/tts", {"text": text}, 30, True)
                except Exception:
                    break
                self.clock_cache[text] = wav
            for k in [k for k in self.clock_cache if k not in want]:
                del self.clock_cache[k]

    async def prewarm(self):
        """Fill the TTS cache with the fixed replies (in the background, at start-up)."""
        self.tts_dir = await self.tts_voice_dir()
        for p in TTS_PREWARM:
            try:
                await self.tts(p)
            except Exception as e:
                log(f"tts prewarm failed: {type(e).__name__}: {e}")
                return
        log(f"tts cache: {len(self.tts_cache)} fixed replies ready")

    def stop_speaking(self):
        """Cancel a reply being streamed: parts not yet published are dropped (the one playing ends)."""
        self.say_gen = getattr(self, "say_gen", 0) + 1

    async def say(self, text, cache=True, now=False):
        """Speak text in the Kokoro voice. TTS_STREAM: in sentence parts (plan_parts), the first
        synthesized and played at once, the rest synthesized in the background meanwhile and each
        published when the part before it has finished playing. A newer say() or stop_speaking()
        cancels the parts not yet published."""
        if BRAIN and not now and echo_actions.collecting(" ".join(text.split())):   # spoken once, at the end of the brain's turn (now: a notice while something slow runs)
            return
        speech = " ".join(text.split())
        self.last_said = speech
        self.caption = speech if len(speech) <= 118 else speech[:118].rsplit(" ", 1)[0] + "…"   # bridge keeps 120 chars
        if len(speech) > 400:
            cut = speech[:400]
            speech = cut[:max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! ")) + 1] or cut
        self.stop_speaking()
        if not TTS_STREAM:
            return await self._say_two(speech, cache)
        gen = self.say_gen
        parts = plan_parts(speech)
        t0 = time.monotonic()
        futs = [asyncio.get_running_loop().create_future() for _ in parts]

        async def produce():
            for p, f in zip(parts, futs):
                try:
                    f.set_result(await self.tts(p, cache))
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    f.set_exception(e)
                    return
        prod = asyncio.ensure_future(produce())
        try:
            wav, cached = await futs[0]
            self.lat.update(tts_ms=(time.monotonic() - t0) * 1000, tts_cached=cached, parts=len(parts))
            if gen != self.say_gen:
                return
            prev = (await self.speak_wav(wav), time.monotonic(), wav, getattr(self, "play_probe", None))
            seams = []
            for i in range(1, len(parts)):
                try:
                    nxt, _ = await futs[i]
                except Exception as e:
                    log(f"tts of part {i + 1}/{len(parts)} failed ({type(e).__name__}: {e}); stopping there")
                    return
                ready = time.monotonic()
                seen = await self._wait_seam(*prev, first=(i == 1), gen=gen)
                if gen != self.say_gen:
                    log(f"reply cancelled before part {i + 1}/{len(parts)}")
                    return
                late = time.monotonic() - ready
                seams.append(seen)
                secs = await self.speak_wav(nxt, show=False, probe=True)
                prev = (secs, time.monotonic(), nxt, self.play_probe)
                log(f"part {i + 1}/{len(parts)} published ({len(parts[i])} chars; ready "
                    f"{late:.2f}s before its seam; previous start {seen})")
            if seams:
                self.lat["seam"] = ",".join(dict.fromkeys(seams))
        finally:
            prod.cancel()

    async def _wait_seam(self, secs, t_pub, wav, probe, first, gen):
        """Sleep until the previous part's last word has ended (+ -SEAM_EARLY). Its start: the mic onset
        (part one only: later parts start while the speaker is already loud), else the Echo's audio log,
        else a guess. Returns how the start was known."""
        lead, trail = wav_edges(wav)
        started = None
        if probe is not None:
            try:
                started = await asyncio.wait_for(asyncio.shield(probe), 2.0)
            except Exception:
                started = None
        while gen == self.say_gen:
            if first and self.onset_at:
                start = self.onset_at - lead
            elif started:
                start = started
            else:
                start = t_pub + (PLAY_START_GUESS if first else SEAM_START_GUESS)
            wait = start + secs - trail - SEAM_EARLY - time.monotonic()
            if wait <= 0:
                break
            await asyncio.sleep(min(wait, 0.1))
        return "seen in mic" if first and self.onset_at else "from echo log" if started else "guessed"

    async def _say_two(self, speech, cache):
        """The old two-part reply (ECHO_TTS_STREAM=off), unchanged."""
        first, rest = split_first(speech) if SPLIT_MIN_CHARS and len(speech) >= SPLIT_MIN_CHARS else (speech, "")
        t0 = time.monotonic()
        wav, cached = await self.tts(first, cache)
        self.lat.update(tts_ms=(time.monotonic() - t0) * 1000, tts_cached=cached, parts=2 if rest else 1)
        secs1 = await self.speak_wav(wav)
        if not rest:
            return
        t_pub1 = time.monotonic()
        try:
            wav2, _ = await self.tts(rest, cache)
        except Exception as e:
            log(f"tts of the second part failed ({type(e).__name__}: {e}); first part only")
            return
        # wait until part one's last word: its first sound is seen in the mic (else guessed); Kokoro
        # leaves ~0.05 s of silence before and ~0.2 s after the words
        lead, trail = wav_edges(wav)
        probe, started = getattr(self, "play_probe", None), None
        if probe is not None:
            try:
                started = await asyncio.wait_for(asyncio.shield(probe), 2.0)
            except Exception:
                started = None
        while True:
            if self.onset_at:
                start = self.onset_at - lead
            elif started:
                start = started
            else:
                start = t_pub1 + PLAY_START_GUESS
            wait = start + secs1 - trail - SEAM_EARLY - time.monotonic()
            if wait <= 0:
                break
            await asyncio.sleep(min(wait, 0.1))
        seen = "seen in mic" if self.onset_at else "from echo log" if started else "guessed"
        self.lat["seam"] = seen
        await self.speak_wav(wav2, show=False)
        log(f"second part published ({len(rest)} chars; part one start {seen})")

    async def wait_unmuted(self, q):
        while self.muted():
            await asyncio.sleep(0.05)
        while not q.empty():      # drop anything heard while the Echo was talking
            q.get_nowait()

    async def wake_session(self, q):
        """Feed audio to openWakeWord until it reports a detection, or a screen tap (TAP) comes."""
        self.via_tap = False
        self.barged = False
        self.det_score = None    # wake log: set by _read_detection for this session only
        self.gate_pcm = None
        self.start_wait = VAD_START_WAIT
        if TAP and self.take_tap():      # a tap kept from during the last reply: no wake word needed
            self._tap_start(fed=0)
            return
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(*WAKE), 5)
        except BaseException:
            self.wake_ok = False
            raise
        det = tapf = None
        try:
            await wy_send(w, "detect", {"names": wake_names(self.args)})
            await wy_send(w, "audio-start", AUDIO_FMT)
            self.wake_ok = True
            det = asyncio.ensure_future(self._read_detection(r))
            fed = 0
            loud_at = None
            ring = collections.deque(maxlen=PREROLL_CHUNKS)
            lvl_ring = collections.deque(maxlen=int(round(1.0 / CHUNK_S)))   # wake log: ~1 s, memory only, never stored
            whole = collections.deque(maxlen=echo_wakegate.ring_chunks(CHUNK_S) if echo_wakegate is not None else 0)     # memory only
            gate_ring = (collections.deque(maxlen=echo_wakegate.ring_chunks(CHUNK_S))   # wake STT gate: memory only
                         if WAKEGATE != "off" and echo_wakegate is not None else None)
            while not det.done():
                if TAP and tapf is None:
                    tapf = asyncio.ensure_future(self.tap_evt.wait())
                get = asyncio.ensure_future(q.get())
                await asyncio.wait({get, det} | ({tapf} if tapf else set()), return_when=asyncio.FIRST_COMPLETED)
                if not get.done():
                    get.cancel()
                    if det.done():
                        break
                    tapf = None
                    if self.take_tap():
                        self._tap_start(fed)
                        return
                    continue
                item = get.result()
                if item is None:
                    raise EOFError("mic source ended")
                ring.append(item)
                whole.append(item)
                chunk = item[1]
                if WAKELOG:
                    lvl_ring.append(chunk)
                if gate_ring is not None:
                    gate_ring.append(chunk)
                level = rms(chunk)
                if level > self.noise_floor() * 2.5:
                    loud_at = time.monotonic()
                else:
                    self.floor.append(level)
                self._floor_n += 1
                if self._floor_n % 40 == 0:
                    self.floor_meds.append(self.noise_floor())
                await wy_send(w, "audio-chunk", dict(AUDIO_FMT, timestamp=int(fed * 1000 / RATE)), chunk)
                fed += CHUNK
            name, ts = det.result()
            self.t_wake = time.monotonic()
            if WAKEGATE != "on":      # gate on: the flash waits for the gate (a rejected wake shows nothing)
                self.vs.set("wake")       # first thing: the screen flash should be instant
            self.wake_ring, self.wake_whole = list(ring), list(whole)
            if gate_ring is not None:
                self.gate_pcm = b"".join(gate_ring)
                gate_ring.clear()
            lat = f"{(time.monotonic() - loud_at) * 1000:.0f} ms after last loud chunk" if loud_at else "n/a"
            self.lat = {"t_wake": self.t_wake}
            if loud_at:
                self.lat["wake_ms"] = (self.t_wake - loud_at) * 1000
            log(f"WAKE '{name}' at stream t={ts / 1000 if ts is not None else fed / RATE:.2f}s "
                f"(fed {fed / RATE:.2f}s; latency {lat}; floor rms {self.noise_floor():.0f})")
            self.wake_meta = self.new_wake_meta(name, ts, fed, list(lvl_ring)) if WAKELOG else None
            lvl_ring.clear()
        finally:
            if det and not det.done():
                det.cancel()
            if tapf and not tapf.done():
                tapf.cancel()
            w.close()

    def new_wake_meta(self, name, ts, fed, chunks):
        """echo_wakelog: the context of this wake, measured now (levels of ~1 s before it, no audio kept).
        Keys starting with "_" are working state, not logged."""
        now = time.monotonic()
        m = {"ts": round(time.time(), 3), "wake": name,
             "stream_s": round(ts / 1000 if ts is not None else fed / RATE, 2),
             "floor_rms": round(self.noise_floor()),
             "wake_ms": round(self.lat["wake_ms"]) if "wake_ms" in self.lat else None,
             "since_tts_s": round(now - self.last_tts_end, 1) if self.last_tts_end else None,
             "_t": now, "_after": echo_wakelog.Levels(), "_gen": getattr(self, "say_gen", 0)}
        m.update(echo_wakelog.levels_of(chunks, "before"))
        m.update(getattr(self, "det_score", None) or echo_wakelog.score_fields({}))
        self.det_score = None
        return m

    def snap_wake(self, heard):
        """echo_wakelog: what followed the wake, taken before any follow-up window (which is not the wake's turn)."""
        m = self.wake_meta
        if m is None or "_out" in m:
            return
        duck = media_duck.default()
        tl = getattr(self, "tier_last", None)
        m["_out"] = dict(heard=heard, route=str(self.lat.get("route") or ""),
                         spoke=getattr(self, "say_gen", 0) != m["_gen"], answered=self.lat.get("answer"),
                         ha_code=self.lat.get("ha_code"), tier_reason=getattr(tl, "reason", None) if tl else None,
                         music=bool(getattr(duck, "api_paused", None) is not None or getattr(duck, "paused", None)
                                    or getattr(duck, "_playing", False)))
        m["ack_skipped"] = bool(getattr(self, "ack_skipped", False))

    def write_wake_row(self, heard):
        """echo_wakelog: one line for this wake. The HA reads (volume, TV) and the write run in a daemon thread,
        so the wake loop never waits; any failure only costs the line."""
        m, self.wake_meta = self.wake_meta, None
        if m is None:
            return
        self.wake_meta = m
        self.snap_wake(heard)
        self.wake_meta = None
        out = m.pop("_out")
        m["after"] = m.pop("_after").as_dict("after")
        live = not getattr(getattr(self, "args", None), "inject", False)
        tv = getattr(self, "tv", None)

        def run():
            vol = tv_on = None
            if live:
                if m.get("score") is None and m.get("ts"):   # no score in the event: the container log line
                    try:
                        m.update(echo_wakelog.score_from_logs(m["ts"], m.get("wake")))
                    except Exception:
                        pass
                vol = ha_music_volume()
                if tv is not None:
                    try:
                        sts = [str((tv.ha.state(e) or {}).get("state") or "") for e in (echo_tv.TCL, echo_tv.ONN)]
                        tv_on = any(x == "on" for x in sts) if any(sts) else None
                    except Exception:
                        tv_on = None
            try:
                echo_wakelog.default().write(echo_wakelog.build_row(m, volume=vol, tv_on=tv_on, **out))
            except Exception as e:
                log(f"wake log write failed: {type(e).__name__}")
        th = threading.Thread(target=run, name="echo-wakelog", daemon=True)
        gt = m.pop("_gate_task", None)
        if gt is not None and not gt.done():     # a shadow gate check still running: write when it ends (<= its timeout)
            gt.add_done_callback(lambda _t: th.start())
        else:
            th.start()
        return th

    def gate_mode(self) -> str:
        """The wake STT gate's mode for this wake: off for a tap, or when there is no gate audio."""
        if echo_wakegate is None or getattr(self, "via_tap", False) or self.gate_pcm is None:
            return "off"
        return WAKEGATE

    async def wake_gate_on(self) -> bool:
        """ECHO_WAKE_STT_GATE=on, before the ack: False = drop this wake silently (logged as gate_reject).
        STT failure or timeout fails open (True, gate_match null). The transcript is never kept or logged."""
        pcm, self.gate_pcm = self.gate_pcm, None
        match, ms = await echo_wakegate.check(pcm, transcribe)
        m = self.wake_meta
        if m is not None:
            m.update(gate_match=match, gate_ms=ms)
        self.lat["gate_ms"] = ms
        if match is False:
            log(f"wake gate: rejected, not the wake phrase ({ms} ms)")
            if WAKELOG and m is not None:
                m["gate_reject"] = True
                try:
                    self.write_wake_row(None)
                except Exception as e:
                    log(f"wake log failed: {type(e).__name__}: {e}")
            self.wake_meta = None
            return False
        log(f"wake gate: {'passed' if match else 'no answer, fail open'} ({ms} ms)")
        self.t_wake = self.lat["t_wake"] = time.monotonic()   # the ack and its blank window start from now
        self.vs.set("wake")
        return True

    def wake_gate_shadow(self):
        """ECHO_WAKE_STT_GATE=shadow, after the ack: the same check in the background; only the wake log row
        changes (gate_match, gate_ms). Returns the task (tests wait on it)."""
        pcm, self.gate_pcm = self.gate_pcm, None
        m = self.wake_meta
        if m is not None:
            m.update(gate_match=None, gate_ms=None)    # stays null if the row is written before the check ends

        async def run():
            match, ms = await echo_wakegate.check(pcm, transcribe)
            if m is not None:
                m.update(gate_match=match, gate_ms=ms)
            log(f"wake gate (shadow): match {match} ({ms} ms)")
        task = asyncio.ensure_future(run())
        if m is not None:
            m["_gate_task"] = task
        return task

    def _tap_start(self, fed):
        """Same state as a wake detection, minus the wake word: no pre-roll (the audio before a tap
        is only music or the room), the ack always plays, and a longer wait for the first word."""
        self.wake_meta = None   # a tap is not a wake word: not in the wake log
        self.gate_pcm = None    # a tap never goes through the wake STT gate
        self.t_wake = time.monotonic()
        self.vs.set("wake")
        self.via_tap = True
        self.start_wait = TAP_START_WAIT
        self.wake_ring, self.wake_whole = [], []
        self.lat = {"t_wake": self.t_wake, "tap": True}
        log(f"TAP: listening without the wake word (fed {fed / RATE:.2f}s; floor rms {self.noise_floor():.0f})")

    async def _read_detection(self, r):
        while True:
            t, d, _ = await wy_recv(r)
            if t == "detection":
                if WAKELOG:     # wake score from the patched wake container; None fields with the stock image
                    self.det_score = echo_wakelog.score_fields(d)
                return d.get("name"), d.get("timestamp")

    async def window_text(self, whole, ring, win):
        """(transcript of what was said around the wake detection, does it come from the longer audio?). The 0.4 s in ring begin
        in the middle of "Jarvis", and the speech model writes that half as another word ("Harvest, cancel all timers"). So it
        gets the whole phrase, and what follows the phrase is the command. If the phrase is not in the transcript, nothing tells
        where the command begins: then ring is used."""
        if len(whole) > len(ring):
            text = echo_wakegate.after(await transcribe(b"".join([c for _, c in whole] + win)))
            if text is not None:
                return text, True
        return await transcribe(b"".join([c for _, c in ring] + win)), False

    async def capture(self, q):
        """Starts at the wake detection. Energy VAD on the live stream; audio from the speech
        start is streamed to Whisper as it arrives (long pauses shortened). Chunks inside the
        chime window are ignored by the VAD (they neither start nor end a command) but are
        kept for Whisper, so words said over the chime are not lost. Returns the transcript,
        or None."""
        floor = self.noise_floor()
        self._meter = 0
        start_thr, stop_thr = floor * getattr(self, "start_mult", 2.5), floor * 1.8   # start_mult: follow-up window
        t_wake = self.t_wake
        blank = None
        if self.chime_url and not self.ack_skipped:   # where the ack plays, in the mic stream (+ margin); see ACK_PLAY_GUESS
            hold = ACK_HOLD if self.ack_pending else 0.0
            blank = [t_wake, t_wake + hold + ACK_PLAY_GUESS + self.chime_len + ACK_MARGIN]
        ack_seen = False
        duck = media_duck.default()
        music_cut = False         # music paused at the wake word: thresholds go back to the quiet room
        win = []                  # every chunk inside the ack window (speech said over the ack is kept)
        post = []                 # chunks after the window, before the speech start
        ring = list(self.wake_ring)
        whole, self.wake_whole = list(self.wake_whole), ()
        whole_used = False        # the audio for the speech model begins before "Hey Jarvis": see window_text()
        rescue, rescue_used, use_win = None, False, False     # window rescue (WINDOW_STT)
        win_heard = ""            # the window transcript, kept in case the final one loses the words
        pre = collections.deque((c for _, c in self.wake_ring), maxlen=PREROLL_CHUNKS)
        ws = WhisperStream()
        await ws.open()
        log(f"capture started +{(time.monotonic() - t_wake) * 1000:.0f} ms after wake "
            f"(pre-roll {len(pre) * CHUNK_S:.2f}s, floor {floor:.0f}{', chime window kept out of the VAD' if blank else ''})")
        started, loud_run, quiet, gap, saw_chime = False, 0, 0, [], False
        mx_skip = mx_open = 0.0; n_skip = n_open = 0      # diagnostics for 'no speech' (max level inside/outside the ignore window)
        t_start = last_loud = 0.0
        captured = 0
        spec, spec_sent = None, -1      # speculative transcription of the audio so far

        def command_of(text):
            return (echo_wakegate.after(text) or text) if whole_used else text

        async def transcribe_command(audio):
            return command_of(await transcribe(audio))

        def drop_spec():
            nonlocal spec
            if spec is not None:
                spec.cancel()
                spec = None
        try:
            while True:
                item = await asyncio.wait_for(q.get(), 10)
                if item is None:
                    return None
                t, chunk = item
                level = rms(chunk)
                wm = self.wake_meta
                if wm is not None and wm.get("_after") is not None and t - wm["_t"] <= echo_wakelog.WINDOW_S:
                    wm["_after"].add(chunk)    # wake log: level numbers only
                if self.ack_pending:      # ACK_HOLD: speech in the first moments -> no ack, else play it now
                    if level > start_thr:
                        self.ack_pending, self.ack_skipped = False, True
                        blank = None
                        log(f"ack skipped: speech +{(t - t_wake) * 1000:.0f} ms after the wake")
                    elif t - t_wake >= ACK_HOLD:
                        self.ack_pending = False
                        self.publish_ack()
                if blank and not ack_seen and t - t_wake < 1.5 and level > max(ONSET_RMS, floor * 6):
                    ack_seen = True       # the ack is heard: the window ends a clip's length after it
                    blank[1] = max(blank[1], t - CHUNK_S + self.chime_len + ACK_MARGIN)
                if not music_cut and getattr(duck, "api_paused", None) is not None:
                    music_cut = True
                    qf = self.quiet_floor()
                    cut_end = duck.api_paused + MUSIC_STOP_S   # until the music has really stopped
                    blank = [t_wake, max(blank[1] if blank else 0.0, cut_end)]
                    if qf < floor:
                        log(f"music paused at the wake word: VAD floor {floor:.0f} -> {qf:.0f}, "
                            f"start-of-speech ignored until +{(cut_end - t_wake) * 1000:.0f} ms")
                        floor = qf
                        start_thr, stop_thr = floor * getattr(self, "start_mult", 2.5), floor * 1.8   # start_mult: follow-up window
                skip = bool(blank and blank[0] <= t <= blank[1])
                if skip:
                    mx_skip, n_skip = max(mx_skip, level), n_skip + 1
                else:
                    mx_open, n_open = max(mx_open, level), n_open + 1
                self._meter += 1
                if self._meter % 2 == 0:      # ~6 Hz level for the on-screen meter
                    self.vs.level(level_of(level, floor))
                now = time.monotonic()
                if not started:
                    pre.append(chunk)
                    if skip:
                        win.append((t, level, chunk))
                        if post and rescue_used and not use_win:
                            rescue, rescue_used = None, False   # the window re-opened (a late ack): look again
                    else:
                        loud_run = loud_run + 1 if level > start_thr else 0
                        post.append((t, level, chunk))
                        if WINDOW_STT and blank and rescue is None and not rescue_used:
                            # the window just closed: was anything said in it (or straight after "Jarvis")?
                            ring_loud = any(l > start_thr for l in (rms(c) for _, c in ring[-2:]))
                            if ring_loud or any(l > start_thr for _, l, _ in win):
                                rescue = asyncio.ensure_future(self.window_text(whole, ring, [c for _, _, c in win]))
                            else:
                                rescue_used = True     # a quiet window: nothing to look at
                    rescued = False
                    if rescue is not None and not rescue_used and (rescue.done() or loud_run >= 2):
                        rescue_used = True
                        try:
                            heard, whole_used = await asyncio.wait_for(asyncio.shield(rescue), 1.5)
                        except Exception as e:
                            heard = ""
                            log(f"window transcription failed ({type(e).__name__})")
                        use_win = bool(window_words(heard))
                        win_heard = heard if use_win else ""
                        whole_used = whole_used and use_win
                        log(f"window audio: {T(heard)!r} -> {'speech in the window' if use_win else 'wake word/ack only'}")
                        rescued = use_win and loud_run < 2
                    if loud_run >= getattr(self, "start_run", 2) or rescued:   # start_run: follow-up window (3)
                        started, t_start, last_loud, quiet, gap = True, t, t, 0, []
                        send = list(pre)
                        if use_win:
                            # the command began in the window (or right after "Jarvis"): send all of it;
                            # strip_ack()/window_words() remove the wake word and the "Yes"
                            before = whole if whole_used else ring
                            send = [c for _, c in before] + [c for _, _, c in win] + [c for _, _, c in post]
                            loud = [x for x in win + post if x[1] >= stop_thr]
                            if rescued:
                                firsts = [x[0] for x in win + post if x[1] > start_thr]
                                t_start = firsts[0] if firsts else (win[0][0] if win else t)
                                last_loud = loud[-1][0] if loud else t_start
                                quiet = sum(1 for x in post if x[0] > last_loud)
                            saw_chime = True    # words confirmed: never dropped as a wake-word tail
                            log(f"speech began in the ack window: {(len(before) + len(win)) * CHUNK_S:.2f}s "
                                f"of wake/ack audio kept")
                        elif win and t - blank[1] < 0.3 and any(l > start_thr for _, l, _ in win[-3:]):
                            # speech that began over the ack (loud at the end of the window, and the start
                            # right after it): send the window audio too; strip_ack() removes the "Yes".
                            # Kept with WINDOW_STT too: when the ack drowns the first word, the window
                            # transcript is only "Yes" although the command started under it.
                            after = [c for c in pre if all(c is not w for _, _, w in win)]
                            send = [c for _, _, c in win] + after
                            use_win = use_win or WINDOW_STT is not False
                            log(f"speech began over the ack: {len(win) * CHUNK_S:.2f}s of ack window kept")
                        for c in send:
                            await ws.send(c)
                        captured = len(send)
                        log(f"speech start +{(t_start - t_wake) * 1000:.0f} ms after wake (rms {level:.0f}"
                            f"{', from the window' if rescued else ''})")
                        if rescued:
                            continue
                    elif now - t_wake > getattr(self, "start_wait", VAD_START_WAIT):
                        log(f"no speech within {getattr(self, 'start_wait', VAD_START_WAIT):.0f} s of the "
                            f"{'tap' if getattr(self, 'via_tap', False) else 'wake word'} "
                            f"(max level in ignore window {mx_skip:.0f} over {n_skip} chunks, outside {mx_open:.0f} over {n_open}; "
                            f"start threshold {start_thr:.0f}, floor {floor:.0f})")
                        return None
                    continue
                captured += 1
                if skip:   # chime window: never ends a command (loud = maybe speech), never starts one
                    for c in gap[:MAX_GAP_CHUNKS] + [chunk]:
                        await ws.send(c)
                    gap, saw_chime = [], True
                    if level >= stop_thr:
                        quiet, last_loud = 0, t
                elif level < stop_thr:
                    quiet += 1
                    gap.append(chunk)     # held back: only the first MAX_GAP_CHUNKS of a pause are sent
                else:
                    for c in gap[:MAX_GAP_CHUNKS]:
                        await ws.send(c)
                    gap, quiet, last_loud = [], 0, t
                    await ws.send(chunk)
                if spec is not None and ws.sent != spec_sent:
                    drop_spec()           # more audio came: the speculative transcript is stale
                spoken = last_loud - t_start + CHUNK_S   # t_start is the 2nd loud chunk
                need = VAD_SILENCE_SHORT if spoken < VAD_SHORT_SPEECH else VAD_SILENCE
                if (DANGLE_S > need and spec is not None and spec.done() and not spec.cancelled()
                        and spec.exception() is None and dangling_tail(spec.result())):
                    need = DANGLE_S       # it stopped on "some", "the", "play" ...: more is coming
                if spec is None and quiet >= SPEC_QUIET and spoken >= SPEC_MIN_SPEECH:
                    spec_sent = ws.sent   # the final audio would be exactly this plus gap[:3]
                    spec = asyncio.ensure_future(transcribe_command(b"".join(ws.buf + gap[:3])))
                early = None
                if (EARLY_END and spec is not None and spec.done() and not spec.cancelled()
                        and spec.exception() is None and spoken >= EARLY_MIN_SPEECH
                        and (complete_command(spec.result())
                             or (EARLY_GENERAL and quiet >= GENERAL_QUIET and sounds_complete(spec.result())))):
                    early = spec.result()
                if early is not None or quiet * CHUNK_S >= need or t - t_start > VAD_MAX:
                    if (early is None and t_start - t_wake < WAKE_TAIL and spoken < WAKE_TAIL and not saw_chime
                            and not getattr(self, "via_tap", False)):   # a tap has no wake-word tail
                        drop_spec()
                        log(f"ignored a {spoken + 2 * CHUNK_S:.2f}s burst right after the wake (wake word tail)")
                        ws.close()
                        ws = WhisperStream()
                        await ws.open()
                        started, loud_run = False, 0
                        pre = collections.deque(gap[-PREROLL_CHUNKS:], maxlen=PREROLL_CHUNKS)
                        continue
                    self.t_voice_end = last_loud     # arrival time of the last loud chunk
                    how = "early (complete command)" if early is not None else "endpoint"
                    self.lat.update(speech_ms=(last_loud - t_start + 2 * CHUNK_S) * 1000,
                                    endpoint_ms=(now - last_loud) * 1000,
                                    how="early" if early is not None else "vad")
                    log(f"speech end: voice stopped +{(self.t_voice_end - t_wake):.2f}s after wake, "
                        f"{how} {now - self.t_voice_end:.2f}s later; {captured * CHUNK_S:.2f}s heard, "
                        f"{ws.sent / (RATE * WIDTH):.2f}s sent to whisper")
                    self.vs.set("thinking", hint="Understanding")
                    t0 = time.monotonic()
                    text, src = None, "stream"
                    if spec is not None:
                        try:
                            text, src = await spec, "speculative"
                        except Exception as e:
                            log(f"speculative transcription failed ({type(e).__name__}); using the stream")
                            text = None
                    if text is None:
                        for c in gap[:3]:
                            await ws.send(c)
                        text = command_of(await ws.finish())
                    if use_win:
                        fb = window_fallback(text, win_heard)
                        if fb is not text:
                            log(f"final transcript {T(text)!r} lost the window words; using the window "
                                f"transcript {T(fb)!r}")
                            text = fb
                    if self.chime_url and ACK_TEXT and text:
                        clean = strip_ack(text)
                        if WINDOW_STT:
                            if use_win:   # "Hey, Jarvis. Pause. Yes." -> "Pause."
                                clean = _ACK_TAIL.sub("", strip_ack(_WAKE_LEAD.sub("", clean)))
                            if not window_words(clean):
                                log(f"heard only the wake word or the ack ({T(text)!r}); no command")
                                self.lat["only_heard"] = text      # echo_followup: my name alone keeps the window open
                                self.lat.update(stt_ms=(time.monotonic() - t0) * 1000, stt=src)
                                return None
                        if clean != text:
                            log(f"removed the ack from the transcript: {T(text)!r} -> {T(clean)!r}")
                            text = clean
                    log(f"whisper done in {time.monotonic() - t0:.2f}s ({src}; "
                        f"{time.monotonic() - self.t_voice_end:.2f}s after end of speech)")
                    self.lat.update(stt_ms=(time.monotonic() - t0) * 1000, stt=src)
                    if self.want_audio:
                        extra = len(whole) - len(ring) if whole_used else 0        # nothing from before the wake word in a message
                        self.last_cmd_pcm = b"".join(ws.buf)[extra * CHUNK_BYTES:]   # a voice message: this command's audio, memory only
                    return text
        finally:
            drop_spec()
            if rescue is not None and not rescue.done():
                rescue.cancel()
            ws.close()

    def _note_play(self, fut):
        if fut.cancelled():
            return
        try:
            t = fut.result()
        except Exception:
            return
        if t is not None and "t_pub" in self.lat and "play_ms" not in self.lat:
            self.lat["play_ms"] = (t - self.lat["t_pub"]) * 1000
            self.lat["play_src"] = "echo log"

    def note_onset(self, chunk):
        """While a reply is being published: the first loud chunk is the Echo's speaker starting."""
        now = time.monotonic()
        dt = now - self.onset_watch
        if dt > 2.5:
            self.onset_watch = None
        elif dt > 0.05 and rms(chunk) > max(ONSET_RMS, self.noise_floor() * 6):
            self.onset_at, self.onset_watch = now - CHUNK_S, None
            if "t_pub" in self.lat and "play_ms" not in self.lat:
                self.lat["play_ms"] = (self.onset_at - self.lat["t_pub"]) * 1000
                self.lat["play_src"] = "mic"

    def log_latency(self):
        """One line per command with every stage in ms, for tuning (no audio, no text)."""
        L = self.lat
        if not L.get("route"):
            return
        def ms(k):
            return f"{L[k]:.0f}" if k in L else "-"
        parts = [f"route={L['route']}", f"wake {ms('wake_ms')}"] + ([f"gate {ms('gate_ms')}"] if "gate_ms" in L else [])
        parts += [f"speech {ms('speech_ms')}", f"endpoint {ms('endpoint_ms')} ({L.get('how', '-')})", f"stt {ms('stt_ms')}"]
        for k, name in (("brain_ms", "brain"), ("ha_ms", "ha"), ("claude_ms", "claude"), ("nav_ms", "nav"), ("local_ms", "local"), ("tier_ms", "tier")):
            if k in L:
                parts.append(f"{name} {ms(k)}")
        if "tts_ms" in L:
            parts.append(f"tts {ms('tts_ms')}{' (cache)' if L.get('tts_cached') else ''}"
                         f"{' x' + str(L.get('parts')) + ' ' + L.get('seam', '') if (L.get('parts') or 1) > 1 else ''}")
        if "publish_ms" in L:
            parts.append(f"publish {ms('publish_ms')}")
            parts.append(f"play {ms('play_ms')}{' (' + L['play_src'] + ')' if 'play_src' in L else ''}")
            if "t_voice_end" in L:
                pub = (L["t_pub"] - L["t_voice_end"]) * 1000
                snd = f"{pub + L['play_ms']:.0f}" if "play_ms" in L else "-"
                parts.append(f"| speech end->publish {pub:.0f}, ->sound {snd}")
        log("latency: " + " | ".join(parts) + " ms")
        self.write_timing(L)

    def write_timing(self, lat):
        """echo_timing: one line of numbers for this request, written in a daemon thread so the microphone never waits for the disk."""
        if echo_timing is None or not echo_timing.ENABLED or getattr(getattr(self, "args", None), "inject", None):
            return
        row = echo_timing.build_row(lat)

        def run():
            try:
                echo_timing.write(row)
            except OSError as e:
                log(f"timing log write failed: {type(e).__name__}")
        threading.Thread(target=run, name="echo-timing", daemon=True).start()

    async def agenda_intent(self, vi, va, text):
        """Agenda from calendar.family through HA (echo_calendar.py). The sentences are built here: event text
        is never sent to Claude, never logged, and its speech is not cached on disk. Returns False only for a
        'when is X' with no such event (the phrase then goes on to HA / Claude as before)."""
        self.lat["route"] = "agenda:" + vi
        log(f"route=agenda {vi}")
        if vi == "agenda.show":
            self.vs.set("thinking", text=text, hint="Opening the calendar")
            data = await asyncio.to_thread(self.agenda.payload)
            if data is None:
                await self.say("I can not reach the calendar right now.")
                return True
            import base64
            frag = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
            try:   # not go_page(): its log line would carry the URL, and the URL carries the events
                await asyncio.to_thread(ensure_wallpanel_front)
                ok, n = await asyncio.to_thread(navigate_verified, AGENDA_URL + "#" + frag)
                log(f"nav agenda: agenda.html {({True: 'CONFIRMED', None: 'sent (unverifiable)', False: 'NOT confirmed'})[ok]}"
                    f" after {n} attempt(s), {len(frag)} bytes of data")
            except Exception as e:
                log(f"nav agenda: page change FAILED {type(e).__name__}")
            await self.say("Here is the calendar.")
            return True
        reply = await asyncio.to_thread(self.agenda.answer, vi, va)
        if reply is None:
            log("agenda: no such event; passing the phrase on")
            return False
        self.vs.set("thinking", text=text, hint=reply)
        await self.say(reply, cache=False)
        return True

    async def go_page(self, url, name):
        """Switch WallPanel's page: make sure it is resumed, publish, and confirm on the Echo (resend if lost)."""
        t0 = time.monotonic()
        try:
            how = await asyncio.to_thread(ensure_wallpanel_front)
            log(f"nav {name}: WallPanel {how} ({time.monotonic() - t0:.2f}s)")
        except Exception as e:
            log(f"nav {name}: front check raised {type(e).__name__}: {e}")
        try:
            t1 = time.monotonic()
            ok, n = await asyncio.to_thread(navigate_verified, url)
            self.lat["nav_ms"] = (time.monotonic() - t0) * 1000
            what = {True: "CONFIRMED on the Echo", None: "sent (unverifiable)", False: "NOT confirmed"}[ok]
            log(f"nav {name}: {url.rsplit('/', 1)[-1]} {what} after {n} attempt(s) ({time.monotonic() - t1:.2f}s)")
            if ok is False:
                self.vs.set("error", hint="Could not switch the page")
        except Exception as e:
            log(f"nav {name}: page change FAILED {type(e).__name__}: {e}")

    def local_tier(self):
        """The local-model Tier, or None (ECHO_LOCAL_TIER=off, import failed): then every caller keeps today's path."""
        if self.tier is None and LOCAL_TIER:
            def bridge(prompt, deadline):   # the whole voice call must finish inside the deadline (the bridge sends nothing before)
                res = http_json("/api/command", {"prompt": prompt, "voice": True}, deadline)
                return str(res.get("result") or "")
            self.tier = echo_local_tier.build(bridge)
        return self.tier

    async def local_answer(self, text, force=None):
        """Route one turn through the tier (a thread: the model and the bridge block). -> Result, or None when the
        tier is off, has nothing to say (junk, action command, IGNORE) or broke: the caller then does what it did before."""
        self.tier_last = None   # the raw Result of this turn (ask_home_assistant reads it: model IGNORE = stay silent)
        tier = self.local_tier()
        if tier is None:
            return None
        try:
            res = await asyncio.to_thread(tier.answer, text, force)
        except Exception as e:
            log(f"local tier error: {type(e).__name__}: {e}")
            return None
        self.tier_last = res
        ft = f"{res.ttft:.0f}" if res.ttft is not None else "-"
        log(f"local tier: tier={res.tier} reason={res.reason!r} first_token_ms={ft} total_ms={res.ms:.0f}"
            f"{' notice' if res.notice else ''}")
        self.lat["local_ms" if res.tier == "local" else "tier_ms"] = res.ms
        return res if res.tier in ("local", "claude", "error") and res.speech else None

    def alert_ctx(self):
        """voice_commands ctx: a ringing timer or reminder makes bare 'stop' / 'okay' an acknowledgement."""
        c = dict(self.timers.ctx()) if self.timers is not None else {}
        if self.reminders is not None and self.reminders.ctx().get("timer_alert"):
            c["timer_alert"] = True
        return c or None

    def _tv_volume(self, delta):
        """Volume keys on the TCL for the loudness guard (a thread: adb blocks)."""
        key = "25" if delta < 0 else "24"

        def run():
            for _ in range(abs(delta)):
                try:
                    subprocess.run(["adb", "-s", echo_tv_hush.SERIAL, "shell", "input", "keyevent", key],
                                   capture_output=True, timeout=5)
                except (OSError, subprocess.SubprocessError) as e:
                    log(f"loud guard: volume key failed ({type(e).__name__})")
                time.sleep(0.15)
        threading.Thread(target=run, daemon=True, name="tv-volume").start()

    def _tv_is_on(self):
        """Is the TCL on? The answer of the last check, refreshed in a thread at most every 10 s (never blocks the mic pump)."""
        now = time.monotonic()
        if now - self._tv_on_at > 10:
            self._tv_on_at = now

            def check():
                try:
                    st = echo_lists.HAClient(HA_API, ha_token, timeout=3).state(echo_tv.TCL).get("state")
                    self._tv_on_state = st not in ("off", "unavailable", "unknown", None)
                except Exception:
                    pass          # keep the last answer
            threading.Thread(target=check, daemon=True, name="tv-state").start()
        return self._tv_on_state

    def current_art(self):
        """The painting that was on screen (read from the art page's title) within the last half hour, or None."""
        if not ART_TITLE["raw"] or time.monotonic() - ART_TITLE["seen"] > echo_art_guide.FRESH_S:
            return None
        art = echo_art_guide.parse_title(ART_TITLE["raw"])
        if art:
            art["n"] = echo_art_guide.index_of(echo_art_guide.load(), art)
        return art

    async def show_art(self, n):
        if n:
            await self.go_page(f"{HA}/art.html?sec=3600&n={n}", "art")    # holds that painting for an hour (or until a tap)

    async def _reply(self, text, reply):
        self.vs.set("thinking", text=text, hint=reply)
        await self.say(reply, cache=False)

    async def _speech_end(self):
        await asyncio.sleep(max(0.0, self.mute_until - time.monotonic()) + 0.2)

    async def message_capture(self, text):
        """The command after "leave a message for X": its audio is the message. True if consumed."""
        rec, pcm = self.msg_rec, self.last_cmd_pcm
        self.msg_rec, self.want_audio, self.last_cmd_pcm = None, False, None
        if rec is None or time.monotonic() > rec["until"]:
            return False
        self.lat["route"] = "message:save"
        if echo_messages.is_cancel(text):
            reply = "Okay, no message."
        elif not pcm:
            reply = "I did not catch that. Say leave a message to try again."
        else:
            item = await asyncio.to_thread(self.msgbox.add, rec["to"], pcm)
            if item is None:
                reply = "I could not save that. The message box may be full."
            else:
                await asyncio.to_thread(echo_notes.handle, "add", {"text": echo_messages.note_text(rec["to"])})
                reply = f"Saved your message{' for ' + rec['to'] if rec['to'] else ''}."
        log(f"route=message save: {T(reply)}")
        await self._reply(text, reply)
        return True

    async def note_capture(self, text):
        """The two-step note. True if answered. Whatever is said next is the note, word for word, and is said back; no model is involved."""
        if self.quick(text):                 # "stop" while something rings
            return False
        waiting, self.note_until, to = time.monotonic() < self.note_until, 0.0, self.note_to
        ni, na = echo_notes.match(text)
        if ni == "add" and not na["text"]:
            self.note_until, self.note_to = time.monotonic() + echo_notes.ASK_S, na.get("to", "")
            reply = echo_notes.ASK_REPLY
        elif not waiting or (not self.lat.get("followup") and echo_notes.looks_like_command(text)):
            return False
        elif echo_notes.is_cancel(text):
            reply = "Okay, no note."
        elif ni or echo_notes.vault_request(text):
            return False                 # a whole new note command instead of the words
        else:
            body = re.sub(r"^(?:hey |ok )?jarvis\b[,.!?]*\s*", "", text.strip(), flags=re.I)
            reply = await asyncio.to_thread(echo_notes.handle, "add", {"text": (f"For {to}: " if to else "") + body[:1].upper() + body[1:]})
        self.lat["route"] = "note:add"
        log("route=note add (two steps)")
        await self._reply(text, reply)
        return True

    async def message_intent(self, mi, ma):
        """-> the reply to speak, or '' when the messages were played here."""
        box = self.msgbox
        if mi == "record":
            to, body = ma["to"], ma["body"]
            if body:   # said in one breath: this utterance's audio also holds the command, so keep the words as a note
                reply = await asyncio.to_thread(echo_notes.handle, "add", {"text": f"For {to}: {body}" if to else body})
                return "I left it as a note." if echo_notes.saved(reply) else reply
            if len(await asyncio.to_thread(box.list)) >= echo_messages.MAX_MESSAGES:
                return "The message box is full. Say play the messages first."
            self.msg_rec = {"to": to, "until": time.monotonic() + 90}
            self.want_audio = True
            return f"Okay. What is the message{' for ' + to if to else ''}?"
        if mi == "clear":
            await asyncio.to_thread(box.clear)
            await asyncio.to_thread(echo_notes.remove_prefix, echo_messages.NOTE_PREFIX, None, echo_messages.NOTE_SUFFIX)
            return "The messages are cleared."
        if mi == "play":
            items = await asyncio.to_thread(box.list)
            if not items:
                return "There are no messages."
            for item in items:
                await self.say(echo_messages.announce_text(item), cache=False)
                gen = self.say_gen
                await self._speech_end()
                if self.say_gen != gen:
                    return ""              # cut by the wake word or a tap: the rest stay in the box
                wav = await asyncio.to_thread(box.wav, item)
                secs = await self.speak_wav(wav)
                await asyncio.sleep(secs + 0.6)
                if self.say_gen != gen:
                    return ""
                await asyncio.to_thread(box.delete, item)
            await asyncio.to_thread(echo_notes.remove_prefix, echo_messages.NOTE_PREFIX, None, echo_messages.NOTE_SUFFIX)
            return ""
        return None

    async def _local_speech(self, messages):
        """A spoken answer from the local model for these messages, or None (no tier, leased, busy, failed, too short)."""
        tier = self.local_tier()
        if tier is None:
            return None
        try:
            if echo_local_tier.RESPECT_LEASE and tier.lease():
                return None
            if tier.busy():
                return None
            r = await asyncio.to_thread(tier.local, messages, False)
            speech = echo_local_tier.clean_for_speech(r.get("text") or "", max_sentences=4, max_chars=560)   # cuts at a sentence end
        except Exception as e:
            log(f"local model failed ({type(e).__name__})")
            return None
        if len(speech) < 60 or echo_local_tier.sentinel(speech + " ") in ("ESCALATE", "IGNORE"):
            return None
        if not speech.endswith((".", "!", "?")):      # the model hit its length cap: keep whole sentences only
            cut = max(speech.rfind(". "), speech.rfind("! "), speech.rfind("? "))
            if cut >= 40:
                speech = speech[:cut + 1]
        return speech

    async def news_brief(self):
        """The dashboard's headlines summed up by the local model (free, no Claude); the plain titles when it is busy or fails."""
        plain = await asyncio.to_thread(echo_news.handle)
        stories = await asyncio.to_thread(echo_news.items)
        speech = await self._local_speech(echo_news.brief_messages(stories)) if stories else None
        log(f"news brief: {'local model, %d chars' % len(speech) if speech else 'reading the titles'}")
        return speech or plain

    async def lookup_reply(self, topic, news=True, media=False):
        """A known show gets its own feed (its latest episodes); anything else is searched (local SearXNG). The local model
        sums up either; the titles are read when it cannot."""
        known = echo_lookup.feed_for(topic)
        if known:
            name, url = known
            items = await asyncio.to_thread(echo_lookup.fetch_feed, url)
            if items:
                speech = await self._local_speech(echo_lookup.feed_messages(name, items))
                log(f"lookup {T(topic)!r}: feed of {T(name)}, {len(items)} titles, {'local model, %d chars' % len(speech) if speech else 'reading the titles'}")
                return speech or echo_lookup.feed_titles(name, items)
            log(f"lookup {T(topic)!r}: the feed of {T(name)} gave nothing; searching instead")
        results = await asyncio.to_thread(echo_lookup.search, topic, None, urllib.request.urlopen, news, media)
        if not results:
            return f"I could not find anything about {topic}."
        speech = await self._local_speech(echo_lookup.messages(topic, results))
        log(f"lookup {T(topic)!r}: {len(results)} results, {'local model, %d chars' % len(speech) if speech else 'reading the titles'}")
        return speech or echo_lookup.read_titles(topic, results)

    async def household_hook(self, text):
        """Phrases that must win over the command table (it reads "play the messages" as Spotify): the vault refusal,
        voice messages, sound watches, the TV volume guard, the painting guide. True if answered."""
        try:
            reply = None
            if echo_notes.vault_request(text):      # the Echo keeps sticky notes only; it cannot open the vault
                self.lat["route"] = "vault:refused"
                reply = echo_notes.VAULT_REPLY
            if reply is None and echo_dogcam.enabled():
                pi, pa = echo_dogcam.match(text)
                if pi:
                    self.lat["route"] = "dogcam:privacy"
                    log(f"route=dogcam privacy {pa}")
                    reply = await asyncio.to_thread(echo_dogcam.handle, pi, pa, echo_lists.HAClient(HA_API, ha_token, timeout=8))
            nk = echo_news.match(text) if echo_news.enabled() else None
            if reply is None and nk:
                self.lat["route"] = "news:" + nk
                log(f"route=news {nk}")
                reply = await (self.news_brief() if nk == "brief" else asyncio.to_thread(echo_news.handle))
            topic = echo_lookup.match(text) if reply is None and echo_lookup.enabled() else None
            if reply is None and topic:
                self.lat["route"] = "lookup"
                log(f"route=lookup {T(topic)!r}")
                self.vs.set("thinking", text=text, hint=f"Searching for {topic}")
                reply = await self.lookup_reply(topic, echo_lookup.wants_news(text), echo_lookup.wants_media(text))
            if reply is None and echo_messages.enabled():
                mi, ma = echo_messages.match(text)
                if mi:
                    self.lat["route"] = "message:" + mi
                    log(f"route=message {mi}")
                    reply = await self.message_intent(mi, ma)
            if reply is None and self.ears is not None:
                ei, ea = echo_ears.match(text)
                if ei:
                    self.lat["route"] = "ears:" + ei
                    log(f"route=ears {ei}")
                    reply = await asyncio.to_thread(self.ears.handle, ei, ea)
            if reply is None and self.loud is not None and echo_loud.enabled():
                li, _ = echo_loud.match(text)
                if li:
                    self.lat["route"] = "loud:" + li
                    log(f"route=loud {li}")
                    reply = self.loud.handle(li)
            if reply is None and echo_art_guide.enabled():
                kind = echo_art_guide.match(text)
                if kind:
                    self.lat["route"] = "art-guide:" + kind
                    log(f"route=art-guide {kind}")
                    art = self.current_art()
                    if art is None:
                        reply = "I have not seen a painting on the screen lately. Say show art first."
                    elif kind == "which":
                        reply = echo_art_guide.which_reply(art)
                    elif kind == "more":
                        n, reply = echo_art_guide.more(art, echo_art_guide.load())
                        await self.show_art(n)
                    else:   # about: show the painting again and let the AI path tell its story
                        await self.show_art(art.get("n"))
                        self.guide_prompt = echo_art_guide.about_prompt(art)
                        return False
            if reply is None:
                return False
            if reply:
                await self._reply(text, reply)
            return True
        except Exception as e:
            log(f"household hook error: {type(e).__name__}: {e}")
            self.vs.set("error", text=text, hint="Something went wrong")
            await self.say("Sorry, that did not work.")
            return True

    async def tv_intent(self, ti, ta, text):
        """One TV action (echo_tv intent): hush, notice, action, spoken reply."""
        self.lat["route"] = "tv:" + ti
        log(f"route=tv {ti} {[t.split('.')[1] for t in ta['targets']]}")
        if ti in ("tv.power_on", "tv.youtube", "tv.open", "tv.search") and getattr(self.tv, "verify_on", False):
            self.vs.set("thinking", text=text, hint="Working on the TV")  # verify may take up to ~30 s (worker thread)
        if self.tv_hush is not None:   # we may have paused the TV at the wake word
            done = await asyncio.to_thread(self.tv_hush.tv_command, text, ti, ta, echo_tv.TCL)
            if done:
                self.vs.set("thinking", text=text, hint=done)
                await self.say(done)
                return True
        try:
            job = asyncio.create_task(asyncio.to_thread(self.tv.handle, ti, ta))
            note = echo_tv.looking_for(self.tv, ti, ta)
            if note:
                try:
                    await self.say(note, cache=False, now=True)
                except Exception as e:  # the notice is optional; the command carries on
                    log(f"tv notice failed: {type(e).__name__}")
            reply = await job
        except Exception as e:
            log(f"tv error: {type(e).__name__}")
            self.vs.set("error", text=text, hint="The TV did not answer")
            await self.say("Sorry, the TV did not answer.")
            return True
        self.vs.set("thinking", text=text, hint=reply)
        await self.say(reply)
        return True

    async def daily_hook(self, text):
        """Shopping list, reminders, scenes. True if answered; False = fall through (HA as before)."""
        try:
            ni, na = echo_notes.match(text) if echo_notes.enabled() else (None, None)
            if ni:   # before TV: the words of a note must never run a command
                self.lat["route"] = "note:" + ni
                log(f"route=note {ni}")
                reply = echo_notes.handle(ni, na)
                self.vs.set("thinking", text=text, hint=reply)
                await self.say(reply, cache=False)
                return True
            if TVCTL and getattr(self, "tv", None) is not None:
                ti, ta = echo_tv.match_tv(text)
                if ti:
                    return await self.tv_intent(ti, ta, text)
            wq = echo_weather.parse(text) if echo_weather.enabled() else None
            if wq:
                self.lat["route"] = "weather:" + wq["topic"]
                log(f"route=weather {wq['topic']}")
                reply = await asyncio.to_thread(echo_weather.handle, wq, echo_lists.HAClient(HA_API, ha_token, timeout=8))
                self.vs.set("thinking", text=text, hint=reply)
                await self.say(reply, cache=False)
                return True
            if REMINDERS and self.reminders is not None:
                ri, ra = echo_reminders.match(text)
                if ri:
                    self.lat["route"] = "reminder:" + ri
                    log(f"route=reminder {ri}")
                    reply = self.reminders.handle(ri, ra)
                    self.vs.set("thinking", text=text, hint=reply)
                    await self.say(reply)
                    return True
            if LISTS and self.lists is not None:
                li, la = echo_lists.match_list(text)
                if li:
                    reply = await asyncio.to_thread(self.lists.handle, li, la)
                    if reply is not None:
                        self.lat["route"] = "list:" + li
                        log(f"route=list {li}")
                        self.vs.set("thinking", text=text, hint=reply)
                        await self.say(reply)
                        return True
            if SCENES and self.lists is not None:
                si, sa = echo_lists.match_scene(text)
                if si:
                    self.lat["route"] = "scene:" + sa["scene"]
                    log(f"route=scene {sa['scene']}")
                    reply = await asyncio.to_thread(self.lists.scene, sa["scene"])
                    self.vs.set("thinking", text=text, hint=reply)
                    await self.say(reply)
                    return True
        except Exception as e:
            log(f"daily hook error: {type(e).__name__}: {e}")
            self.vs.set("error", text=text, hint="Home Assistant did not answer")
            await self.say("Sorry, that did not work.")
            return True
        return False

    async def handle(self, text):
        self.guide_prompt = None
        if self.msg_rec is not None and await self.message_capture(text):   # the words of a message never run as a command
            return
        if PLAY_ASK:
            if time.monotonic() < getattr(self, "play_ask", 0):        # "What should I play?" was just asked
                self.play_ask = 0
                core = (strip_ack(text) if ACK_TEXT else text).strip().strip(".?!, ")
                if core and not _PLAY_NO.match(core) and not re.match(r"^(?:play|put on)\b", core, re.I):
                    log(f"play answer: handled as 'play {T(core)}'")
                    text = "play " + core
            elif bare_play(text):
                self.play_ask = time.monotonic() + PLAY_ASK_S
                self.lat["route"] = "voice:play_ask"
                log("route=play_ask (play with nothing to play)")
                self.vs.set("thinking", text=text, hint="What should I play?")
                return await self.say("What should I play?")
        if echo_notes.enabled() and await self.note_capture(text):   # "leave a note" ... "What should the note say?" ... the words
            return
        pend = self.pending_confirm()   # a yes/no question waits: one answer per question, anything else falls through
        self.confirm = None
        if pend and VOICE_CMDS:
            text = self.confirm_answer(pend, text)   # "go ahead" / "nope" -> the asker's own "yes" / "no"
        fu_reply = self.followup().voice_toggle(text) if FOLLOWUP else None   # 'stop listening for follow-ups'
        if fu_reply:
            self.lat["route"] = "voice:followup"
            self.vs.set("thinking", text=text, hint="Follow-ups")
            return await self.say(fu_reply)
        if ECHO_MUSIC and spotify_echo.pending():
            try:   # "no, the other one" / "the podcast" right after a Spotify pick or question
                fu = await asyncio.to_thread(spotify_echo.followup, text)
            except Exception as e:
                fu = None
                log(f"spotify followup error: {type(e).__name__}: {e}")
            if fu:
                log(f"spotify followup: {T(fu)}")
                self.vs.set("thinking", text=text, hint=fu)
                return await self.say(fu)
        if BRAIN and not self.quick(text) and await echo_actions.turn(self, text, sys.modules[__name__], log):
            return
        await self.lanes(text)

    def quick(self, text):
        """True for words that must not wait for the model: 'stop' / 'okay' while a timer or reminder rings."""
        ctx = self.alert_ctx()
        return bool(ctx and ctx.get("timer_alert") and VOICE_CMDS and voice_commands.match(text, ctx)[0] == "timer.ack")

    async def lanes(self, text):
        """The phrase lanes (before 2026-12-23 every request came here first). Now the backup, and the way to features
        that have their own fixed phrases."""
        if await self.household_hook(text):   # vault capture, voice messages, sound watches, volume guard, painting guide
            return
        # ctx decides the bare words (stop / cancel / yes / no): the timers say whether one is ringing or a sleep timer is set
        vi, va = voice_commands.match(text, self.alert_ctx()) if VOICE_CMDS else (None, {})
        if TVCTL and getattr(self, "tv", None) is not None and echo_tv.app_command(text):
            vi, va = None, {}   # "play X on Netflix" is for the TV, not the Echo's music
        if vi == "timer.ack" and self.reminders is not None:
            self.reminders.ack(release=False)    # "stop" also silences a ringing reminder
        if self.art is not None and vi is None:   # 'show art' / 'art mode' / 'stop art' (ECHO_ART=off: not heard as a command)
            art_done, art_reply = await self.art.command(text)
            if art_done:
                self.lat["route"] = "art"
                self.vs.set("thinking", text=text, hint=art_reply or "Art mode")
                if art_reply:
                    await self.say(art_reply)
                return
        if vi is None and await self.daily_hook(text):   # shopping list, reminders, scenes (ECHO_LISTS / ECHO_REMINDERS / ECHO_SCENES = off: HA as before)
            return
        if self.cooking is not None and await self.cooking_hook(text, vi):   # 'next' = next step while cooking; ECHO_COOKING=off skips
            return
        if vi in echo_timers.INTENTS and self.timers is not None:   # kitchen timers + music sleep timer (ECHO_TIMERS=off: HA as before)
            self.lat["route"] = "timer:" + vi
            log(f"route=timer {vi} {T(va)}")
            reply = self.timers.handle(vi, va)
            if reply:
                self.vs.set("thinking", text=text, hint=reply)
                await self.say(reply)
            return
        if vi in echo_calendar.INTENTS and getattr(self, "agenda", None) is not None:   # ECHO_AGENDA=off: HA / Claude as before
            if await self.agenda_intent(vi, va, text):
                return   # an agenda.when with no matching event goes on to HA / Claude below
        if vi in VOICE_INTENTS:   # after a pending Spotify follow-up, before the old routes
            self.lat["route"] = "voice:" + vi
            log(f"route=voice {vi}")
            return await self.voice_intent(vi, va, text)
        kind, rest = ("command", self.guide_prompt) if self.guide_prompt else route(text)
        self.lat["route"] = kind
        log(f"route={kind}")
        if kind == "claude":
            self.vs.set("thinking", text=text, hint="Opening Claude")
            await self.go_page(CLAUDE_URL, "claude")
            echo_memory.default().on_home()   # dashboard in front again: undo the slim
        elif kind == "spotify" and rest != "app" and SPOTIFY_OPEN != "app":
            self.open_spotify_bg(text)   # a cold Spotify start takes ~10-20 s: do not hold the reply or the mic for it
        elif kind == "music":
            await self.music(text, rest)
        elif kind == "spotify":
            self.vs.set("thinking", text=text, hint="Opening Spotify")
            if hasattr(getattr(self, "mic", None), "guard_pause"):
                self.mic.guard_pause("opening Spotify")   # idle the SPI mic path before the CPU gets starved
            echo_memory.default().before_heavy_app()   # background thread: free room first
            t0 = time.monotonic()
            ok = await asyncio.to_thread(open_spotify)
            self.lat["nav_ms"] = (time.monotonic() - t0) * 1000
            if not ok:
                log("could not open Spotify (is it installed?)")
                self.vs.set("error", text=text, hint="Could not open Spotify")
        elif kind == "home":
            self.vs.set("thinking", text=text, hint="Going home")
            await self.go_page(HOME_URL, "home")
            echo_memory.default().on_home()   # undo the slim, collapse stacked dashboards
        elif kind == "empty":
            self.vs.set("thinking", text=text, hint="Say Claude, then your question")
            await self.say("Say Claude, then your question.")
        elif kind == "other" and self.cooking is not None and self.cooking.unknown_short(text):
            msg = self.cooking.unknown_short(text)   # a mangled 'next' at the stove: say how, do not ask HA
            self.vs.set("thinking", text=text, hint=msg)
            await self.say(msg)
        elif kind == "other":
            await self.ask_home_assistant(text)
        else:
            self.vs.set("thinking", text=text, hint="Asking Claude")
            if self.args.show:
                await asyncio.to_thread(navigate, CLAUDE_URL)
            t0 = time.monotonic()
            ans = await self.local_answer(rest, "claude")   # None with ECHO_LOCAL_TIER=off: today's 120 s bridge call below
            try:
                if ans is not None:   # Claude within 8 s, else the local model with the one-time offline notice
                    reply = ans.speech
                    if ans.tier == "error":
                        self.vs.set("error", text=text, hint="Claude and the local model did not answer")
                    elif ans.tier == "local":
                        self.vs.set("thinking", text=text, hint="Using the local model")
                else:
                    # voice: the bridge uses a fast model and asks for a short spoken answer
                    res = await asyncio.to_thread(http_json, "/api/command", {"prompt": rest, "voice": True}, 120)
                    reply = str(res.get("result") or "No response.")
            except Exception as e:
                reply = "Sorry, the Claude bridge did not answer."
                log(f"bridge error: {type(e).__name__}: {e}")
                self.vs.set("error", text=text, hint="Claude bridge did not answer")
            log(f"bridge replied in {time.monotonic() - t0:.1f}s ({len(reply)} chars)")
            self.lat["claude_ms"] = (time.monotonic() - t0) * 1000
            if self.vs.state == "thinking":
                self.vs.set("thinking", text=text, hint="Getting the voice ready")
            await self.say(reply, cache=False)   # a Claude answer is never kept on disk

    def open_spotify_bg(self, text):
        """'open Spotify': start playback in the background, then (a video episode) bring the landscape
        player up too. Runs as its own task so the command returns at once; a newer 'open' replaces it."""
        prev = getattr(self, "_open_task", None)
        if prev is not None and not prev.done():
            prev.cancel()

        wakes0 = getattr(self, "detections", 0)

        async def run():
            try:
                await self.music(text, "resume")   # background playback; WallPanel and the mic stay
                if OPEN_SPOTIFY_VIDEO:             # music stays behind; quiet: no spoken confirmation
                    await self.show_video(text, quiet=True)
            finally:
                # music()/show_video() set "thinking" after the command loop already went idle: left there it
                # held art mode off ("art: busy:command" every 30 s) and the orb on "thinking" until the next
                # wake (21 min on 2026-11-27). Back to idle unless a newer wake owns the state.
                vs = getattr(self, "vs", None)
                if (vs is not None and vs.state == "thinking" and not getattr(self, "in_capture", False)
                        and getattr(self, "detections", 0) == wakes0):
                    vs.set("idle")

        def done(t):
            if not t.cancelled() and t.exception() is not None:
                log(f"open spotify (background) failed: {type(t.exception()).__name__}: {t.exception()}")

        self._open_task = asyncio.ensure_future(run())
        self._open_task.add_done_callback(done)

    async def music(self, text, cmd):
        """Spotify on the Echo, in the background behind WallPanel (spotify_echo.py), so the mic
        guard never stops the mic. Success is silent (the music itself is the answer, and a
        spoken reply would play over it); errors and "what's playing" are spoken.
        media_duck already paused the music at the wake word; it does not resume after a
        stop/pause command, and it sees the music already playing after play/next/previous."""
        se = spotify_echo
        self.vs.set("thinking", text=text, hint="Spotify")
        duck = media_duck.default()
        wt = getattr(duck, "_wake_thread", None)
        if wt is not None and wt.is_alive():
            await asyncio.to_thread(wt.join, 10)   # let the wake-word pause finish first
        was_playing = getattr(duck, "paused", None) is not None or await asyncio.to_thread(se.playing)
        try:
            if cmd == "pause?" and not was_playing:
                return await self.ask_home_assistant(text)   # a bare "stop" may be meant for a timer
            if cmd in ("pause", "pause?"):
                reply = await asyncio.to_thread(se.pause)
            elif cmd == "now":
                reply = await asyncio.to_thread(se.now_playing)
            elif cmd == "resume":
                reply = await asyncio.to_thread(se.resume)
            elif cmd in ("next", "previous"):
                fn = se.next_track if cmd == "next" else se.previous_track
                await asyncio.to_thread(fn)
                reply = await asyncio.to_thread(se.resume)   # a skip while paused stays paused
            else:   # play:<query>
                reply = await asyncio.to_thread(se.play, cmd.split(":", 1)[1], text)   # raw: digits, apostrophes
        except se.SpotifyError as e:
            log(f"spotify {cmd.split(':')[0]}: {T(e)}")
            self.vs.set("error", text=text, hint=str(e))
            return await self.say(str(e))
        except Exception as e:
            log(f"spotify {cmd.split(':')[0]} error: {type(e).__name__}: {e}")
            self.vs.set("error", text=text, hint="Spotify did not answer")
            return await self.say("Sorry, Spotify did not answer.")
        log(f"spotify {cmd.split(':')[0]}: {T(reply)}")
        if cmd == "now" or cmd.startswith("play:") or "Here is" in reply:   # say WHAT plays, or the question
            await self.say(reply)
            self.after_question(self.lat.get("route"), reply)   # "Did you mean A, or B?" waits for yes / no
        else:
            self.vs.set("thinking", text=text, hint=reply)   # shown on the dashboard orb

    async def voice_intent(self, intent, args, text):
        """Phase-1 commands from voice_commands.py. Read-only answers from the bridge and dogwatch,
        dog pause/resume over dogwatch's own MQTT switch, and music-volume phrases sent to HA's
        capped volume automation. No camera picture is fetched or shown here."""
        vc = voice_commands
        area = intent.split(".")[0]
        self.vs.set("thinking", text=text, hint={"claude": "Asking the bridge", "dog": "Checking the dog",
                                                 "volume": "Volume"}.get(area, "One moment"))
        if intent == "spotify.show_video":
            return await self.show_video(text)
        if intent == "spotify.hide_video":
            return await self.hide_video(text)
        try:
            if intent == "general.repeat":
                reply = self.last_said or "I have not said anything yet."
            elif intent.startswith("volume."):
                return await self.music_volume(intent, args)
            elif intent == "claude.sessions":
                rows = await asyncio.to_thread(http_get, BRIDGE + "/api/sessions", 12)
                reply = vc.sessions_reply(rows if isinstance(rows, list) else [])
            elif intent == "claude.attention":
                st = await asyncio.to_thread(http_get, BRIDGE + "/api/voice_state", 5)
                reply = vc.attention_reply(st.get("attention_detail") or st.get("attention") or [])
            else:   # dog: dogwatch's /status first (it is stopped on purpose since 11-23: then say so)
                try:
                    st = await asyncio.to_thread(http_get, DOGWATCH + "/status", 4)
                except Exception as e:
                    log(f"dogwatch status: {type(e).__name__}: {e}")
                    st = None
                if intent in ("dog.pause", "dog.resume") and st:
                    on = intent == "dog.resume"
                    await asyncio.to_thread(post_json, DOGWATCH + "/watch", {"on": on})   # the dog-camera service: clips and alerts
                    reply = "Watching the dog again." if on else "Dog watching paused. No clips or alerts until you resume."
                else:   # read-only dog questions, or pause/resume with no dogwatch to pause
                    reply = vc.dog_reply(intent, st, time.time())
        except Exception as e:
            log(f"voice {intent} error: {type(e).__name__}: {e}")
            self.vs.set("error", text=text, hint="Could not answer")
            reply = {"claude": "I could not reach the Claude bridge.",
                     "dog": "The dog watcher is not answering."}.get(area, "Sorry, that did not work.")
        log(f"voice {intent}: {T(reply)}")
        await self.say(reply, cache=not intent.startswith("claude."))   # session names stay off the disk

    async def show_video(self, text, quiet=False):
        """'show the video': Spotify's landscape video player in front (spotify_echo.show_video).
        The mic guard stops the mic just before Spotify comes up, as for 'show the Spotify app'; it is
        back on when the dashboard is (automatic return after a pause, a tap, or the host command)."""
        se = spotify_echo
        self.vs.set("thinking", text=text, hint="Opening the video")
        duck = media_duck.default()
        wt = getattr(duck, "_wake_thread", None)
        if wt is not None and wt.is_alive():
            await asyncio.to_thread(wt.join, 10)   # the wake-word pause first, so its state is final
        loop = asyncio.get_running_loop()
        mic = getattr(self, "mic", None)

        def before_raise():
            if hasattr(mic, "guard_pause"):
                loop.call_soon_threadsafe(mic.guard_pause, "showing the Spotify video")
            echo_memory.default().before_heavy_app()   # free room first: Spotify video + the dashboard WebView ran the Echo out of RAM
        try:
            shown, reply = await asyncio.to_thread(se.show_video, before_raise)
        except se.SpotifyError as e:
            log(f"video: {T(e)}")
            if quiet:
                return
            self.vs.set("error", text=text, hint=str(e))
            return await self.say(str(e))
        except Exception as e:
            log(f"video error: {type(e).__name__}: {e}")
            if quiet:
                return
            self.vs.set("error", text=text, hint="Spotify did not answer")
            return await self.say("Sorry, Spotify did not answer.")
        log(f"video: {T(reply)}")
        if shown:
            self.vs.set("thinking", text=text, hint=reply)   # silent: the video is the answer
        elif not quiet:
            await self.say(reply)

    async def hide_video(self, text):
        """'back to the dashboard' / 'hide the video': WallPanel in front (Spotify keeps playing or
        stays paused), landscape locked, then the home dashboard page. Heard only while the
        dashboard is in front (the mic guard), so it mostly fixes rotation and leaves other pages."""
        self.vs.set("thinking", text=text, hint="Back to the dashboard")
        try:
            msg = await asyncio.to_thread(spotify_echo.return_to_dashboard, "voice")
            echo_memory.default().on_home()            # dashboard in front again: undo the slim
            log(f"video: {msg}")
        except Exception as e:
            log(f"video: return failed {type(e).__name__}: {e}")
        await self.go_page(HOME_URL, "home")

    async def music_volume(self, intent, args):
        """'turn the music up' / 'music volume 6': never above VOICE_VOLUME_CAP, never raises a level
        already at or over it, 'max' is one step, one 'set' raises at most 4. HA then clamps to 1..15."""
        cur = await asyncio.to_thread(ha_music_volume)
        if cur is None:   # unknown level: only HA's own +-2 steps (its 1..15 clamp applies), no blind set
            if intent == "volume.down":
                sentence = "volume down"
            elif VOICE_VOLUME_CAP >= 15 and (intent == "volume.up" or args.get("level") in ("max", None)):
                sentence = "volume up"
            else:
                return await self.say("I could not read the volume, so I left it alone.")
        else:
            target, at_cap = voice_commands.volume_target(intent, args, cur, VOICE_VOLUME_CAP)
            if target == cur:
                return await self.say(f"That is the voice limit, volume {cur}." if at_cap else f"Volume {cur}.")
            sentence = f"set volume to {target}"
        log(f"volume: {intent} {args} current={cur} cap={VOICE_VOLUME_CAP} -> HA '{sentence}'")
        await self.ask_home_assistant(sentence)

    async def ask_home_assistant(self, text):
        """Anything that is not navigation or Claude: HA's conversation agent answers."""
        self.vs.set("thinking", text=text, hint="Asking Home Assistant")
        t0 = time.monotonic()
        try:
            rtype, code, speech = await asyncio.to_thread(self.ha.ask, text)
            self.lat["ha_ms"] = (time.monotonic() - t0) * 1000
            log(f"home assistant replied in {time.monotonic() - t0:.1f}s: {rtype}"
                f"{'/' + code if code else ''} ({len(speech)} chars)")
            if code:
                self.lat["ha_code"] = code   # wake log
            if not speech:
                speech = "Done." if rtype == "action_done" else "Sorry, Home Assistant had no answer."
        except Exception as e:
            log(f"home assistant error after {time.monotonic() - t0:.1f}s: {type(e).__name__}: {e}")
            self.vs.set("error", text=text, hint="Home Assistant did not answer")
            speech = "Sorry, Home Assistant did not answer."
            rtype = code = None
        private = False
        # HA's own "the sentence did not apply" codes (default_agent._MATCH_ERROR_CODES): no_intent_match and
        # no_valid_targets (an intent template matched TV talk, e.g. "... first place in the NFC North", but no
        # device). These go to the tier: rules, local model, Claude. failed_to_handle / unknown mean HA tried to
        # act and failed, so HA's reply is kept. Junk and action commands keep HA's reply (a real "turn off the
        # kitchen light" with no such light still says so); a model IGNORE (overheard talk) is silent.
        # ECHO_LOCAL_TIER/ECHO_LOCAL_CHAT=off: HA's reply as before.
        if rtype == "error" and code in HA_NO_MATCH_CODES:
            ans = await self.local_answer(text)
            if ans is not None:
                speech, private = ans.speech, True
                self.lat["answer"] = ans.tier   # a model answered: the follow-up window may open
                self.vs.set("thinking", text=text, hint="Asking Claude" if ans.tier == "claude" else "Using the local model")
            elif echo_local_tier is not None and echo_local_tier.not_addressed(getattr(self, "tier_last", None)):
                log(f"not addressed to me (HA {code}, model IGNORE): staying silent")
                self.lat["route"] = str(self.lat.get("route", "other")) + ":ignored"
                self.vs.set("idle")
                return
        if self.vs.state == "thinking":
            self.vs.set("thinking", text=text, hint="Getting the voice ready")
        if private:
            await self.say(speech, cache=False)   # a model answer is never kept on disk
        else:
            await self.say(speech)

    async def main(self, mic):
        self.mic = mic
        q = asyncio.Queue(maxsize=200)
        if CHIME:
            chime = None
            if ACK_TEXT:
                try:
                    chime = await asyncio.to_thread(http_json, "/api/tts", {"text": ACK_TEXT}, 30, True)
                except Exception as e:
                    log(f"ack phrase failed ({e}); using the tone")
            if chime:
                full = wav_seconds(chime)
                chime = trim_wav(chime)
                log(f"ack trimmed to its voice: {full * 1000:.0f} -> {wav_seconds(chime) * 1000:.0f} ms")
            chime = chime or make_chime()
            self.chime_len = wav_seconds(chime)
            self.chime_url = await asyncio.to_thread(install_chime, chime)
            log(f"wake chime on ({self.chime_len * 1000:.0f} ms, {self.chime_url})")
        log(f"listening for '{', '.join(wake_names(self.args))}' (capture starts at the wake detection; "
            f"chime {'on' if CHIME else 'off'})")

        bark = None
        if echo_bark.enabled() and not self.args.inject:
            bark = echo_bark.BarkWatch(echo_lists.HAClient(HA_API, ha_token, timeout=8), log=log, video_clip=echo_bark.request_video_clip)

        live = None
        if echo_live_audio.enabled() and not self.args.inject:
            live = echo_live_audio.LiveAudio(log=log)
            try:
                await live.start()
            except OSError as e:
                log(f"live audio off: {type(e).__name__}")
                live = None

        ears = None
        if echo_ears.enabled() and not self.args.inject:
            loop = asyncio.get_running_loop()
            ears = echo_ears.Ears(lambda t: loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._timer_say(t))),
                                  floor=self.quiet_floor, log=log)
        self.ears = ears
        self.bq = asyncio.Queue(maxsize=echo_barge.QUEUE_CHUNKS) if BARGE and not self.args.inject else None
        barge_t = asyncio.ensure_future(self.barge_watch()) if self.bq is not None else None

        async def bark_watch():
            while True:
                await asyncio.to_thread(bark.refresh)
                await asyncio.sleep(60)

        async def pump():
            async for c in mic.chunks():
                self.last_chunk = time.monotonic()
                if self.onset_watch is not None:
                    self.note_onset(c)
                if not self.muted():
                    if bark is not None:
                        bark.feed(c)   # returns at once; only buffers while the phone is away
                    if live is not None:
                        live.feed(c)   # sends only to a connected camera view
                    if ears is not None:
                        ears.feed(c)   # scores nothing unless a "tell me when" watch or a lesson is open
                    if self.loud is not None and self.loud.on and not self.in_capture and self.vs.state == "idle":
                        self.loud.feed(rms(c))   # the TV volume guard (started by voice)
                    if q.full():
                        q.get_nowait()
                    q.put_nowait((time.monotonic(), c))
                elif self.bq is not None and echo_barge.ready(time.monotonic(), self.mute_until, intercom_muted(), self.in_capture):
                    if self.bq.full():
                        self.bq.get_nowait()
                    self.bq.put_nowait((time.monotonic(), c))   # the Echo is speaking: for the barge-in listener only
            await q.put(None)     # inject source finished

        async def stats():
            while True:
                await asyncio.sleep(60)
                if mic.started:
                    up = time.monotonic() - mic.started
                    log(f"stats: {mic.samples / RATE:.1f}s audio in {up:.1f}s wall, "
                        f"restarts {mic.restarts}, floor rms {self.noise_floor():.0f}, wakes {self.detections}")

        async def heartbeat():
            while True:   # tells the pages the wake word is being listened for (idle dot)
                if self.wake_ok and time.monotonic() - self.last_chunk < 5:
                    self.vs.heartbeat()
                await asyncio.sleep(15)

        async def video_watch():
            spotify_echo.log = log
            while True:
                try:
                    delay, msg = await in_daemon_thread(spotify_echo.watch_tick)   # adb: never holds a SIGTERM
                    if msg:
                        log(msg)
                except Exception as e:
                    log(f"video watch: {type(e).__name__}: {e}")
                    delay = 60.0
                await asyncio.sleep(delay)

        watch_t = None
        if not self.args.inject and ECHO_MUSIC and VIDEO_WATCH:
            watch_t = asyncio.ensure_future(video_watch())
        timers_t = None
        if self.timers is not None and not self.args.inject:
            timers_t = asyncio.ensure_future(self.timers.run())
            log(f"timers on: {len(self.timers.timers)} saved (ECHO_TIMERS=off turns it off)")
        if getattr(self, "agenda", None) is not None:
            log(f"agenda on: {echo_calendar.ENTITY} through HA, refresh at most every {echo_calendar.REFRESH_S:.0f} s (ECHO_AGENDA=off turns it off)")
        reminders_t = None
        if self.reminders is not None and not self.args.inject:
            reminders_t = asyncio.ensure_future(self.reminders.run())
            log(f"reminders on: {len(self.reminders.timers)} saved (ECHO_REMINDERS=off turns it off)")
        if LOCAL_TIER and not self.args.inject and self.local_tier() is not None:
            self.tier.start_background()   # Claude reachability probe every 30 s: no turn waits for it
            self.tier.write_status()
            log("local tier on: Claude outage fallback + unmatched speech (ECHO_LOCAL_TIER=off or ECHO_LOCAL_CHAT=off turns it off)")
        tap_t = None
        if TAP and not self.args.inject:
            tap_t = asyncio.ensure_future(self.tap_watch())
            log(f"tap to talk on (bridge long poll {TAP_URL}; ECHO_TAP=off turns it off)")
        kitchen_ts = []
        if self.cooking is not None and not self.args.inject:
            kitchen_ts = [asyncio.ensure_future(self.kitchen_push()), asyncio.ensure_future(self.kitchen_cmd_watch())]
            log(f"cooking mode on: {self.cooking.state} (page {COOK_URL}; ECHO_COOKING=off turns it off)")
        art_t = None
        if self.art is not None and not self.args.inject:
            art_t = asyncio.ensure_future(self.art.run())
            log(f"idle art on: after {self.art.idle_s / 60:g} min, hours {self.art.hours[0] // 60:02d}:{self.art.hours[0] % 60:02d}-"
                f"{self.art.hours[1] // 60:02d}:{self.art.hours[1] % 60:02d} (page {ART_URL}; ECHO_ART=off turns it off)")
        if not self.args.inject:
            asyncio.ensure_future(self.prewarm())
            if BRAIN:
                asyncio.ensure_future(asyncio.to_thread(echo_actions.warm, self, log))
            if TTS_CLOCK:
                asyncio.ensure_future(self.clock_prerender())
        pump_t = asyncio.ensure_future(pump())
        stats_t = asyncio.ensure_future(stats())
        bark_t = asyncio.ensure_future(bark_watch()) if bark is not None else None
        beat_t = asyncio.ensure_future(heartbeat())
        self.vs.set("idle")
        try:
            while True:
                if pump_t.done():
                    pump_t.result()
                    return          # inject source finished
                try:
                    await self.wake_session(q)
                except EOFError:
                    return
                except (OSError, ConnectionError, asyncio.TimeoutError) as e:
                    log(f"wake service error: {e}; retry in 5s")
                    await asyncio.sleep(5)
                    continue
                if pump_t.done():
                    return
                self.detections += 1
                if self.gate_mode() == "on" and not await self.wake_gate_on():
                    continue          # dropped: no ack, glow, duck or capture
                if self.art is not None:   # art mode: the dashboard comes back first (a task: the capture does not wait for the page)
                    asyncio.ensure_future(self.art.activity("wake"))
                self.vs.set("listening")
                media_duck.default().on_wake(getattr(mic, "serial", None))   # background thread
                if self.tv_hush is not None and not self.args.inject:
                    self.tv_hush.on_wake()   # background thread
                echo_memory.default().on_wake()   # WallPanel (overlay) comes to the front at full speed
                if ECHO_MUSIC:   # token, device id and API connection ready before a music command
                    asyncio.get_running_loop().run_in_executor(None, spotify_warm)
                self.ack_skipped = bool(self.chime_url) and not self.ack_wanted()
                if self.ack_skipped:
                    log("ack skipped: the command is already being said")
                self.ack_pending = bool(self.chime_url) and not self.ack_skipped and ACK_HOLD > 0
                if self.chime_url and not self.ack_skipped and not self.ack_pending:
                    self.publish_ack()    # fire and forget; its echo is blanked in capture()
                if self.gate_mode() == "shadow":
                    self.wake_gate_shadow()   # background, after the ack: adds no delay
                text = None
                try:
                    self.in_capture = True
                    try:
                        text = await self.capture(q)
                    finally:
                        self.in_capture = False
                    if text is not None:
                        log(f"heard: {T(text)!r}")
                        if text:
                            gen0, err0 = getattr(self, "say_gen", 0), getattr(self.vs, "err_n", 0)
                            await self.handle(text)
                        else:
                            self.vs.set("error", hint="Didn't catch that")
                        if WAKELOG:
                            self.snap_wake(text)
                        await self.wait_unmuted(q)
                        if text and FOLLOWUP and not self.barged:   # listen a few seconds more without the wake word (echo_followup.py)
                            text = await echo_followup.after_turn(self, q, text, gen0, err0, media_duck.default(), log)
                    else:
                        self.vs.set("error", hint="No command heard")
                except Exception as e:
                    log(f"command failed: {type(e).__name__}: {e}")
                    self.vs.set("error", hint="Something went wrong")
                try:
                    self.log_latency()
                except Exception as e:
                    log(f"latency log failed: {type(e).__name__}: {e}")
                if WAKELOG and self.wake_meta is not None:
                    try:
                        self.write_wake_row(text)
                    except Exception as e:
                        log(f"wake log failed: {type(e).__name__}: {e}")
                self.command_over(text, getattr(mic, "serial", None))
                if self.args.once:
                    return
        finally:
            pump_t.cancel()
            stats_t.cancel()
            if bark_t is not None:
                bark_t.cancel()
            if live is not None:
                live.close()
            if ears is not None:
                ears.score.close()
            if barge_t is not None:
                barge_t.cancel()
            beat_t.cancel()
            if watch_t is not None:
                watch_t.cancel()
            if tap_t is not None:
                tap_t.cancel()
            for kt in kitchen_ts:
                kt.cancel()
            if art_t is not None:
                art_t.cancel()
            if reminders_t is not None:
                reminders_t.cancel()
            if timers_t is not None:
                timers_t.cancel()
            self.vs.set("idle")
            mic.stop()


# ---------------- Selftest ----------------

async def selftest(args):
    ok = True

    def res(name, good, info):
        nonlocal ok
        ok &= bool(good)
        log(f"{'PASS' if good else 'FAIL'} {name}: {info}")

    mic = AdbMic(args.gain)
    try:
        gen = mic.chunks()
        levels = []
        t0 = time.monotonic()
        while len(levels) < 25:   # 2 s
            levels.append(rms(await asyncio.wait_for(gen.__anext__(), 60)))
        levels.sort()
        res("adb mic stream", levels[len(levels) // 2] > 5,
            f"{mic.serial}, 2 s in {time.monotonic() - t0:.1f}s, chunk rms min/med/max "
            f"{levels[0]:.0f}/{levels[12]:.0f}/{levels[-1]:.0f}")
        await gen.aclose()
    except Exception as e:
        res("adb mic stream", False, repr(e))
    finally:
        mic.stop()
    for name, addr in (("openWakeWord", WAKE), ("whisper", WHISPER), ("kokoro tts", TTS)):
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(*addr), 5)
            await wy_send(w, "describe")
            t, d, _ = await asyncio.wait_for(wy_recv(r), 10)
            w.close()
            extra = ""
            if name == "openWakeWord":
                models = [m["name"] for x in d.get("wake", []) for m in x.get("models", [])]
                missing = [n for n in wake_names(args) if n not in models]
                extra = f" models has {', '.join(wake_names(args))}: {not missing}"
                t = "missing-model" if missing else t
            res(name, t == "info", f"{addr[1]} -> {t}{extra}")
        except Exception as e:
            res(name, False, repr(e))
    try:
        txt = await transcribe(bytes(RATE * WIDTH))
        res("whisper transcribe", True, f"1 s silence -> {txt!r}")
    except Exception as e:
        res("whisper transcribe", False, repr(e))
    try:
        body = urllib.request.urlopen(BRIDGE + "/api/health", timeout=5).read()
        res("claude bridge", b"ok" in body, body.decode()[:60])
    except Exception as e:
        res("claude bridge", False, repr(e))
    try:
        wav = await asyncio.to_thread(http_json, "/api/tts", {"text": "Test."}, 30, True)
        rate = struct.unpack("<I", wav[24:28])[0]
        res("bridge tts voice", rate == 24000, f"{len(wav)} bytes, {rate} Hz (24000 = Kokoro)")
    except Exception as e:
        res("bridge tts voice", False, repr(e))
    try:
        rtype, code, speech = await asyncio.to_thread(HAConversation().ask, "what time is it")
        res("home assistant conversation", rtype in ("action_done", "query_answer") and speech,
            f"agent {ha_agent()[0]}: 'what time is it' -> {rtype} {speech!r}")
    except Exception as e:
        res("home assistant conversation", False, f"{type(e).__name__}: {e}")
    try:
        mqtt_publish("echo-listener/selftest", "ping")
        res("mqtt", True, f"{MQTT[0]}:{MQTT[1]} connack ok")
    except Exception as e:
        res("mqtt", False, repr(e))
    wav_ok = os.access(WAV_HOST_PATH, os.W_OK)
    res("reply wav path", True, f"{WAV_HOST_PATH} writable={wav_ok} (else docker exec fallback)")
    log("SELFTEST " + ("OK" if ok else "FAILED"))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true", help="check mic, wake, whisper, tts, bridge, HA, mqtt")
    ap.add_argument("--once", action="store_true", help="handle one wake + command, then exit")
    ap.add_argument("--inject", metavar="WAV", help="use this WAV as the mic (test mode)")
    ap.add_argument("--gain", type=int, default=int(os.environ.get("ECHO_GAIN_SHIFT", 3)),
                    help="spicap gain shift, 6 dB per step (default 3)")
    ap.add_argument("--wake", metavar="MODEL[,MODEL]", help="wake word models to listen for (default: ECHO_WAKE_NAMES, or hey_jarvis)")
    ap.add_argument("--no-show", dest="show", action="store_false",
                    help="do not switch the Echo to the Claude dashboard for Claude commands")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(asyncio.run(selftest(args)))

    async def amain():
        echo_memory.default(serial=SERIAL_WIFI, log=log, dashboard_url=HOME_URL,
                            publish=lambda m: mqtt_publish(TOPIC, m)).start()   # undoes a crashed run's slim
        lis = Listener(args)
        mic = InjectMic(args.inject, lis) if args.inject else AdbMic(args.gain)
        task = asyncio.ensure_future(lis.main(mic))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            log("stopping (signal)")
        finally:
            mic.stop()
            if echo_memory.default().enabled:
                try:
                    echo_memory.default().unslim_sync("stop")   # leave the Echo in its normal state
                except Exception as e:
                    log(f"echo_mem: unslim on stop failed: {e}")

    log(f"echo-listener start pid {os.getpid()}")
    asyncio.run(amain())
    log("echo-listener stopped")


if __name__ == "__main__":
    main()
