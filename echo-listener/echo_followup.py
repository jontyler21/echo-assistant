"""Follow-up window (S6 of the Echo daily-driver plan, 2026-11-25).

After a spoken answer that invites a follow-up (a Claude or local-model answer, a cooking question, any reply
that ends in a question mark), the listener keeps listening for ECHO_FOLLOWUP_S seconds (default 6) with no wake
word and no ack chime. Speech in the window is handled like a normal command; silence ends it quietly (no
reply, no "No command heard"). A tap on Talk during the window starts a normal tap session (ack, 6 s wait).

Guards against false triggers (TV, music, the Echo's own voice):
- never after an error, "stop"/"cancel"/"thanks", or a plain device command (lights, music, timers, steps);
- never while music plays unless the wake word paused it (media_duck holds it paused through the window);
- the window opens only after the reply's mute (PLAY_DELAY + reply + COOLDOWN) plus GUARD_S more, and the
  audio heard until then is dropped (the TTS tail); the Echo's AEC still runs on every chunk;
- speech must start above ONSET_MULT x the noise floor (wake/tap: 2.5x) for ONSET_RUN chunks in a row
  (wake/tap: 2), so a steady TV or fan below that never opens a command;
- a transcript that is only a closer or a usual Whisper noise phrase ("thank you", "you") ends it quietly;
- at most MAX_CHAIN windows in a row.
Conversation mode (ECHO_CONVERSATION=on, 2026-12-23): the window also opens after ordinary commands (weather, lights,
timers, lists, going to a page), so one wake word starts a conversation. It ends on silence, a closer, an error,
overheard talk (no reply) or words nobody understood. Music and TV keep the old rules: no window after their
commands, nor (for a plain command) while the wake word holds them paused, so they resume at once. A window ends
before a timer or reminder is due, because alerts wait while the mic is open.
Switches: ECHO_CONVERSATION=off (old rules), ECHO_FOLLOWUP=off (kill switch), ECHO_FOLLOWUP_S=0 (same), or by voice "stop listening for
follow-ups" / "listen for follow-ups again" (kept in ~/.local/state/echo-listener/followup.json).
Pure logic plus one async driver that uses the listener's own capture()/handle(); no audio of its own.
"""
import asyncio
import json
import os
import re
import time


def _on(v):
    return str(v).strip().lower() not in ("0", "off", "false", "no", "none")


def _num(name, default, lo, hi):
    try:
        return max(lo, min(hi, float(os.environ.get(name, default))))
    except ValueError:
        return float(default)


LOG_TEXT = _on(os.environ.get("ECHO_LOG_TEXT", "on"))
ENABLED = _on(os.environ.get("ECHO_FOLLOWUP", "on"))
SECONDS = _num("ECHO_FOLLOWUP_S", 6, 0.0, 15.0)
ONSET_MULT = _num("ECHO_FOLLOWUP_ONSET", 3.5, 2.5, 10.0)   # speech start threshold, x noise floor (wake/tap: 2.5)
ONSET_RUN = int(_num("ECHO_FOLLOWUP_RUN", 3, 2, 8))         # loud 80 ms chunks in a row (wake/tap: 2)
GUARD_S = _num("ECHO_FOLLOWUP_GUARD", 0.35, 0.0, 2.0)      # extra quiet after the reply's mute (TTS tail)
MAX_CHAIN = int(_num("ECHO_FOLLOWUP_MAX", 3, 1, 50))
TALK = _on(os.environ.get("ECHO_CONVERSATION", "off"))
MIN_WINDOW_S = 1.0      # conversation mode: no window when a timer or reminder is due sooner than this
MUSIC_CHECK_S = 1.5
NAMED_S = 4.0           # "Hey Jarvis" alone in a window: listen this much longer for the command (as after a wake word)
NAMED_TRIES = 2         # at most this often in one window
STATE_PATH = os.path.expanduser(os.environ.get("ECHO_FOLLOWUP_STATE", "~/.local/state/echo-listener/followup.json"))
HINT = "Listening for a follow-up"

QUESTION_COOK = {"cook.ask", "cook.how_much", "cook.convert"}   # cooking questions; steps and timers are commands
_CLOSERS = re.compile(
    r"^(?:(?:ok(?:ay)?|no|yes|alright|all right),? )?(?:stop(?: it| that| talking| listening)?|cancel(?: that)?|"
    r"never ?mind|forget it|that'?s (?:all|it|fine|good)|no thanks?(?: you)?|nothing(?: else)?|nope|"
    r"thanks?(?: you)?(?: very much| so much)?|thank you(?: very much| so much)?|cheers|got it|perfect|great|"
    r"cool|ok(?:ay)?|done|good|quiet|be quiet|shut up|go away|bye|goodbye|good night)(?: (?:jarvis|thanks|thank you))?$")
_NOISE = {"", "you", "the", "a", "uh", "um", "hmm", "mm", "oh", "ah", "so", "and", "i", "bye", "music",
          "thanks for watching", "thank you for watching", "subtitles by the amara org community",
          "please subscribe", "applause", "laughter", "silence"}
_NAME_ONLY = re.compile(r"^\W*(?:(?:hey|hi|ok|okay)\W+)?(?:jarvis|jervis)\W*$", re.I)
_FU = r"follow[- ]?ups?(?: questions?)?"
_OFF = re.compile(r"\b(?:stop|don'?t|do not|no more|turn off|disable|quit|without)\b.*\b" + _FU + r"\b|"
                  r"\b" + _FU + r"\b (?:off|mode off)\b")
_ON = re.compile(r"\b(?:start|turn on|enable|resume|keep)\b.*\b" + _FU + r"\b|\blisten for " + _FU + r"\b|"
                 r"\b" + _FU + r"\b (?:on|mode on)\b")


def _said(text):
    return text if LOG_TEXT or not text else f"({len(text.split())} words)"


def norm(text):
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"^(?:hey |ok |okay )?jarvis\b[,.!?]*\s*", "", t.strip())
    return " ".join(re.sub(r"[^a-z0-9' -]", " ", t).split())


def is_closer(text):
    return bool(_CLOSERS.match(norm(text)))


def is_noise(text):
    n = norm(text).replace("-", " ")
    return n in _NOISE or not re.search(r"[a-z0-9]", n)


class FollowUp:
    def __init__(self, enabled=None, seconds=None, path=STATE_PATH, log=print, music_playing=None, talk=None):
        self.enabled = ENABLED if enabled is None else enabled
        self.seconds = SECONDS if seconds is None else seconds
        self.talk = TALK if talk is None else talk
        self.path = path
        self.log = log
        self.music_playing = music_playing      # () -> bool, blocking (spotify_echo.playing); None = unknown
        self.voice_off = False
        try:
            with open(self.path) as f:
                self.voice_off = bool(json.load(f).get("off"))
        except (OSError, ValueError, AttributeError):
            pass

    def active(self):
        return bool(self.enabled and self.seconds > 0 and not self.voice_off)

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"off": self.voice_off, "t": int(time.time())}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            self.log(f"follow-up: could not save the voice setting ({type(e).__name__})")

    def voice_toggle(self, text):
        """'stop listening for follow-ups' / 'listen for follow-ups again' -> the reply, else None."""
        if not self.enabled:
            return None
        n = norm(text)
        if "follow" not in n:
            return None
        if _OFF.search(n):
            self.voice_off = True
            self._save()
            self.log("follow-up: turned off by voice")
            return "Okay, no more follow-up listening. Say listen for follow-ups to turn it back on."
        if _ON.search(n):
            self.voice_off = False
            self._save()
            self.log("follow-up: turned on by voice")
            return "Okay, I'll listen for a follow-up after my answers."
        return None

    def decide(self, heard, route, reply, error, answer=None, cook_intent=None, confirm=False,
               held=False, ha_code=None):
        """-> (open, reason). route: the listener's lat['route']; answer: 'local'/'claude' when a model answered
        unmatched speech; reply: the text just spoken ('' when nothing was said); confirm: the reply asked a
        yes/no question that is still waiting (the listener's pending_confirm); held: the wake word paused music or
        the TV, which waits to resume; ha_code: Home Assistant's error code when it did not understand."""
        if not self.active():
            return False, "off"
        if error:
            return False, "error"
        if not reply and not (self.talk and route in ("home", "claude")):   # pages open without a spoken reply
            return False, "no reply"
        if confirm:
            return True, "yes/no question"
        if is_closer(heard):
            return False, "closer"
        route = route or ""
        if route == "command":
            return True, "claude answer"
        if answer in ("local", "claude"):
            return True, f"{answer} answer"
        if route.startswith("cook:") and route[5:] in QUESTION_COOK:
            return True, "cooking question"
        if reply.rstrip().endswith("?") and not route.startswith("timer:"):
            return True, "reply asks a question"
        if self.talk:
            if ha_code:
                return False, "not understood"
            if held:
                return False, "music or TV waits to resume"
            if route.startswith("tv:"):
                return False, "tv command"
            return True, "conversation"
        return False, "command"

    def music_ok(self, duck, route, confirm=False):
        """-> (ok, why). Music the wake word paused stays paused through the window (fine); music that is
        playing now would leak into the window, so no window then. confirm: Spotify asked 'Did you mean...?'
        (nothing new plays yet), so check the music instead of refusing every music route."""
        if duck is not None and (getattr(duck, "paused", None) is not None or getattr(duck, "api_paused", None) is not None):
            return True, "music paused by the wake word"
        if not confirm and (route or "").startswith(("music", "spotify", "cook:spotify")):
            return False, "music command"
        if self.music_playing is None:
            return True, "no music check"
        return None, "check"


async def _music_now(fu):
    try:
        return bool(await asyncio.wait_for(asyncio.to_thread(fu.music_playing), MUSIC_CHECK_S))
    except Exception:
        return True       # unknown: be safe, no window


def _confirm_waits(lis):
    """True while the listener's yes/no question (pending_confirm, 2026-11-27) waits for an answer."""
    pc = getattr(lis, "pending_confirm", None)
    try:
        return bool(pc()) if callable(pc) else False
    except Exception:
        return False


def _held(lis, duck):
    """True while music or the TV, paused by the wake word, waits for the end of the command."""
    return any(getattr(o, k, None) is not None for o, k in
               ((duck, "paused"), (duck, "api_paused"), (getattr(lis, "tv_hush", None), "paused")))


def _alert_in(lis):
    """Seconds until the next timer or reminder alert (0 or less: due now), or None."""
    left = []
    for m in (getattr(lis, "timers", None), getattr(lis, "reminders", None)):
        if m is not None:
            left += [t["end" if t["state"] == "running" else "next_alert"] - m.clock() for t in m.timers]
    return min(left) if left else None


def _drain(q):
    while not q.empty():
        try:
            q.get_nowait()
        except Exception:
            break


async def after_turn(lis, q, heard, gen0, err0, duck=None, log=print):
    """Run follow-up windows after a handled command. lis: the Listener (capture, handle, wait_unmuted, vs, lat,
    say_gen, last_said, tap_evt, take_tap, _tap_start, publish_ack, chime_url, timers, log_latency). gen0/err0:
    say_gen and the error count before handle(). Returns the last heard text (for media_duck's resume veto)."""
    fu = lis.followup()
    last = heard
    for n in range(1, MAX_CHAIN + 1):
        if fu is None:
            return last
        route = lis.lat.get("route")
        reply = lis.last_said if lis.say_gen != gen0 else ""
        error = getattr(lis.vs, "err_n", 0) != err0
        confirm = _confirm_waits(lis)
        ok, why = fu.decide(last, route, reply, error, lis.lat.get("answer"), confirm=confirm,
                            held=_held(lis, duck), ha_code=lis.lat.get("ha_code"))
        if ok:
            mok, mwhy = fu.music_ok(duck, route, confirm)
            if mok is None:
                playing = await _music_now(fu)
                mok, mwhy = (not playing), ("music playing" if playing else "no music")
            if not mok:
                ok, why = False, mwhy
        wait = fu.seconds
        if ok and fu.talk and not confirm:
            due = _alert_in(lis)
            if due is not None and due < wait:
                wait = due
                if due < MIN_WINDOW_S:
                    ok, why = False, "a timer or reminder is due"
        if not ok:
            if why not in ("off",):
                log(f"follow-up window: not opened ({why})")
            return last
        try:
            lis.log_latency()
        except Exception:
            pass
        res = await window(lis, q, fu, n, why, log, wait)
        if res is None:
            lis.lat = {}
            return last
        kind, text = res
        gen0, err0 = lis.say_gen, getattr(lis.vs, "err_n", 0)
        try:
            if text:
                log(f"heard: {_said(text)!r}")
                await lis.handle(text)
            else:
                lis.vs.set("error", hint="Didn't catch that" if kind == "tap" else "No command heard")
            await lis.wait_unmuted(q)
        finally:
            lis.in_capture = False
        if text:
            last = text
        if kind == "tap" and not text:
            lis.lat = {}
            return last
    log(f"follow-up window: chain limit {MAX_CHAIN} reached")
    try:
        lis.log_latency()
    except Exception:
        pass
    lis.lat = {}
    return last


async def _capture(lis, q, n, log):
    """lis.capture(), and again when only the wake word was said: "Hey Jarvis", a pause, then the command. Nothing is dropped
    in between (the queue keeps the sound), and no "Yes?" is played, which would talk over the command."""
    for left in range(NAMED_TRIES, -1, -1):
        text = await lis.capture(q)
        heard = text if text is not None else lis.lat.get("only_heard")
        if not left or not _NAME_ONLY.match(heard or ""):
            return text
        due = _alert_in(lis)
        wait = NAMED_S if due is None else min(NAMED_S, due)
        if wait < MIN_WINDOW_S:
            return text
        log(f"follow-up window: heard only my name; listening {wait:.3g} s more")
        lis.t_wake, lis.start_wait = time.monotonic(), wait
        lis.lat = {"t_wake": lis.t_wake, "followup": n}
        lis.vs.set("listening", hint=HINT)


async def window(lis, q, fu, n, why, log=print, wait=None):
    """One window. -> None (nothing heard: quiet end), ('voice', text) or ('tap', text|None)."""
    if GUARD_S:
        await asyncio.sleep(GUARD_S)
    await lis.wait_unmuted(q)       # a late timer alert or a streamed part: wait it out, drop what it left
    _drain(q)
    if lis.take_tap():               # a tap kept during the reply: today's tap session
        return await _tap_turn(lis, q, log)
    lis.t_wake = time.monotonic()
    lis.via_tap = True               # no wake word, so no wake-word-tail rule; no pre-roll
    wait = fu.seconds if wait is None else wait
    lis.start_wait = wait
    lis.wake_ring, lis.wake_whole = [], []
    lis.ack_skipped, lis.ack_pending = True, False    # no chime: nothing to blank out
    lis.lat = {"t_wake": lis.t_wake, "followup": n}
    lis.start_mult, lis.start_run = ONSET_MULT, ONSET_RUN
    lis.vs.set("listening", hint=HINT)
    log(f"FOLLOW-UP: window {n} open for {wait:.3g} s ({why}; floor rms {lis.noise_floor():.0f}, "
        f"start x{ONSET_MULT:g} for {ONSET_RUN} chunks)")
    lis.in_capture = lis.in_followup = True
    cap = asyncio.ensure_future(_capture(lis, q, n, log))
    tapw = asyncio.ensure_future(lis.tap_evt.wait())
    try:
        await asyncio.wait({cap, tapw}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        lis.in_followup = False
        lis.__dict__.pop("start_mult", None)
        lis.__dict__.pop("start_run", None)
        if not tapw.done():
            tapw.cancel()
    if not cap.done():             # a tap on Talk: drop the window, start today's tap session
        cap.cancel()
        try:
            await cap
        except BaseException:
            pass
        lis.in_capture = False
        if lis.take_tap():
            log("follow-up window: tap on Talk, starting a tap session")
            return await _tap_turn(lis, q, log)
        return None
    lis.in_capture = False
    try:
        text = cap.result()
    except Exception as e:
        log(f"follow-up window: capture failed ({type(e).__name__}: {e}); closed")
        return None
    if text is None:
        log(f"follow-up window: nothing said in {wait:.3g} s; closed quietly")
        return None
    rings = lis.timers is not None and lis.timers.ringing()
    answer = _confirm_waits(lis)     # "okay" / "nope" / "never mind" answer a yes/no question: not closers then
    if not rings and (is_noise(text) or (is_closer(text) and not answer)):
        log(f"follow-up window: heard {_said(text)!r} ({'closer' if is_closer(text) else 'noise'}); closed quietly")
        return None
    lis.in_capture = True            # handled like a command: timers wait until it is answered
    return "voice", text


async def _tap_turn(lis, q, log=print):
    lis._tap_start(0)
    lis.vs.set("listening")
    lis.ack_skipped, lis.ack_pending = False, False
    if lis.chime_url:
        lis.publish_ack()
    lis.in_capture = True
    try:
        text = await lis.capture(q)
    except Exception as e:
        log(f"tap after follow-up: capture failed ({type(e).__name__}: {e})")
        text = None
    if text is None:
        lis.in_capture = False
        lis.vs.set("error", hint="No command heard")
        return None
    return "tap", text
