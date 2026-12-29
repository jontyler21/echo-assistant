#!/usr/bin/env python3
"""Local-model tier for the Echo voice assistant.

A spoken turn that the regex intents and Home Assistant did not handle is answered by the local model
(any OpenAI-style server on this computer) when it is simple, and by Claude (the bridge's voice call) when it is
hard. With the internet or the Claude API down, every turn is answered locally with a spoken notice.

Routing, in order (see decide() and Tier.answer()):
  1. rules      junk transcripts are dropped; obvious "needs Claude" turns (news, tools, the vault, code,
                long analysis) are escalated without touching the GPU.
  2. the model  everything else goes to the local model, whose system prompt lets it reply with the single
                word ESCALATE (it cannot answer well) or IGNORE (not addressed to it). The sentinel is the
                first token, so an escalation costs one time-to-first-token, not a whole answer.
  3. a net      a local answer that admits it cannot know ("I don't have access to real-time ...") is
                treated as ESCALATE.

Privacy: the local call goes to a loopback address only (checked), and nothing here opens a listening
socket. Standard library only, so it runs under the listener's `python3 -I`.

Kill switch: ECHO_LOCAL_TIER=off (Tier.answer() then returns tier "off" and the caller keeps today's path).
"""
import collections
import http.client
import json
import os
import re
import socket
import threading
import time

from echo_wakename import NAME

ENABLED = os.environ.get("ECHO_LOCAL_TIER", "on").lower() not in ("0", "off", "false", "no")
CHAT_ENABLED = os.environ.get("ECHO_LOCAL_CHAT", "on").lower() not in ("0", "off", "false", "no")   # step 2 only
LOCAL_HOST = os.environ.get("ECHO_LOCAL_HOST", "127.0.0.1")
LOCAL_PORT = int(os.environ.get("ECHO_LOCAL_PORT", "8080"))
LOCAL_MODEL = os.environ.get("ECHO_LOCAL_MODEL", "local-model")
# Endpoints in order of preference, "port:model id". The first one that answers /v1/models is used. ECHO_LOCAL_PORT / ECHO_LOCAL_MODEL,
# when set, pin one endpoint.
ENDPOINTS = [(int(p), m) for p, m in (e.split(":", 1) for e in os.environ.get(
    "ECHO_LOCAL_ENDPOINTS", "8080:local-model").split(",") if ":" in e)]
ENDPOINT_FRESH_S = 20.0
LOCAL_MAX_TOKENS = int(os.environ.get("ECHO_LOCAL_MAX_TOKENS", "90"))
LOCAL_CONNECT_S = 0.4        # loopback: a refused or dead port shows at once
LOCAL_FIRST_TOKEN_S = float(os.environ.get("ECHO_LOCAL_FIRST_TOKEN_S", "3.0"))   # the server is busy -> give up
LOCAL_TOTAL_S = float(os.environ.get("ECHO_LOCAL_TOTAL_S", "8.0"))
CLAUDE_DEADLINE_S = float(os.environ.get("ECHO_CLAUDE_DEADLINE_S", "8.0"))       # whole bridge voice call
PROBE_HOST = os.environ.get("ECHO_CLAUDE_PROBE_HOST", "api.anthropic.com")
PROBE_TIMEOUT_S = 1.5        # DNS + TCP connect, hard wall-clock limit
PROBE_FRESH_S = 60.0         # a probe result is trusted this long
BREAKER_S = 120.0            # after a failed Claude call, skip Claude this long
NOTICE_EVERY_S = 600.0       # say the offline notice at most this often
# Prefer Claude while another program has reserved the graphics card with a lease file. "off" = ignore it.
RESPECT_LEASE = os.environ.get("ECHO_LOCAL_RESPECT_LEASE", "on").lower() not in ("0", "off", "false", "no")
LEASE_FILE = os.path.expanduser("~/.local/state/echo-listener/model.lease")
CTX_TTL_S = 300.0            # same 5 minutes as HAConversation
CTX_MAX_MSGS = 6             # three exchanges
MAX_WORDS_SPOKEN = 40        # a longer spoken request is a hard one
LOG_PATH = os.path.expanduser(os.environ.get("ECHO_LOCAL_LOG", "~/.local/state/echo-listener/local-tier.jsonl"))
STATUS_PATH = os.path.expanduser(os.environ.get("ECHO_LOCAL_STATUS", "~/.local/state/echo-listener/local-tier-status.json"))
PROBE_EVERY_S = 30.0         # background reachability probe, so no turn ever waits for it

OFFLINE_NOTICE = "I'm offline, so I'm using my local brain."
CLAUDE_DOWN_NOTICE = "Claude isn't answering, so I'm using my local brain."   # the network probe is fine
OFFLINE_CANT = "I'm offline, and I can't look that up without the internet."
BOTH_DOWN = "Sorry, neither Claude nor my local brain is answering."

# ---- History: v1 also said "Say numbers the way a person would say them aloud";
# on 15 number questions x2 that gave 21/30 right (spelled-out numbers came out wrong: Everest "twenty nine
# thousand one hundred and seventy two feet"), against 28/30 with digits and 30/30 with digits plus thinking
# (results/local_numeric.json). v2 drops the sentence and thinks on arithmetic turns (mathy()). The escalation
# rules were written against LOCAL30/ESCALATE20/JUNK only and were not changed after any held-out run.
# v3: with v2 the model answered "Set a timer for ten minutes." with "Timer set for ten minutes."
# (results/device_commands.json), a false claim. v3 adds the "cannot control" sentence and the _ACTION rule,
# and every set was run again (results/local_run_a3.json).
# v4: the IGNORE sentence adds "mishears people talking to each other ... reply IGNORE" and the
# ask-back is only for a clear request missing one detail. On 10 no-match transcripts
# that reach the model (9 overheard, 1 music request), 4 passes: 8 of the 9 overheard IGNOREd
# in every pass (v3: 5 of 9), the music request still gets "I can't do that", and 0 IGNORE on 95-97 genuine
# turns (LOCAL30 incl. follow-ups, both held-out sets, all must-escalate sets) per pass. Tuned on these
# transcripts, no held-out junk set. The question "Would you call that green?" is still answered in 3 of 4 passes. A stronger variant (bare "it/they" questions = overheard) caught
# it 2/2 but IGNOREd "How long does it take?" and "How is the download doing?", so it was not used. ----

SYSTEM = NAME.call(
    "You are Jarvis, the voice assistant on a kitchen smart speaker. The user's text is a speech "
    "transcript. Answer in plain spoken English, one or two short sentences, with no markdown, no lists, "
    "no emoji and no code.\n"
    "Reply with exactly ESCALATE and nothing else if a good answer needs any of these: current or recent "
    "information such as news, scores, prices or anything that may have changed since your training; the "
    "user's own data such as calendar, email, notes, files or accounts; a web search; writing code, "
    "letters or documents; or a detailed analysis, comparison or plan.\n"
    "Reply with exactly IGNORE and nothing else if the text is not a request to you, such as a stray "
    "word, a sentence fragment or overheard talk. The microphone often picks up and mishears people talking "
    "to each other, so a remark or question that does not make sense as something said to a kitchen "
    "assistant is overheard talk: reply IGNORE.\n"
    "You cannot control lights, devices, timers, alarms, reminders, lists or music, and you must never "
    "say that you did. If asked to, say in one short sentence that you can't do that.\n"
    "Otherwise answer directly. If a clear request to you is missing one detail, ask one short question back.")

# offline: no escalation is possible, so the model must do its best or say plainly that it cannot
SYSTEM_OFFLINE = NAME.call(
    "You are Jarvis, the voice assistant on a kitchen smart speaker. The user's text is a speech "
    "transcript. Answer in plain spoken English, one or two short sentences, with no markdown, no lists, "
    "no emoji and no code.\n"
    "The internet is down. You cannot look anything up and you cannot see the user's calendar, email, "
    "notes or files. If the question needs any of those, say so in one short sentence and offer what you "
    "do know. Never invent news, scores, prices or personal details.\n"
    "You cannot control lights, devices, timers, alarms, reminders, lists or music, and you must never "
    "say that you did. If asked to, say in one short sentence that you can't do that.\n"
    "Reply with exactly IGNORE and nothing else if the text is not a request to you, such as a stray "
    "word, a sentence fragment or overheard talk.")

GREETINGS = frozenset("""hello|hi|hey|hi there|hello there|good morning|good night|good evening|good afternoon
|thanks|thank you|thanks jarvis|thank you jarvis|goodbye|bye|see you""".replace("\n", "").split("|"))
_FRAGMENT_START = re.compile(r"^(?:and|but|so|or|because|with|no|nope|yes|yeah|yep|well|then|also)\b", re.I)

# A device or action command that Home Assistant did not understand must not be "answered" by a model
# that cannot act. The caller keeps Home Assistant's own reply for these.
_ACTION = re.compile(
    r"^(?:please )?(?:turn|switch|dim|brighten|lock|unlock|open|close|start|stop|pause|resume|play|mute|unmute"
    r"|cancel|snooze|remind me|wake me|add|remove|set (?:a|an|the|my)?\s*(?:timer|alarm|reminder|volume|thermostat"
    r"|temperature|lights?|brightness))\b"
    r"|\b(?:timer|alarm)\b.*\b(?:for|at|in)\b|\b(?:lights?|lamp|thermostat|volume) (?:on|off|up|down)\b", re.I)

_ESCALATE_RULES = [
    ("current", re.compile(
        r"\b(?:news|headlines?|latest|who won|who's winning|score of|the score|stock market|stocks?\b|share price"
        r"|price of|bitcoin|crypto|election|right now|this year|this week|this weekend|last night"
        r"|this morning|traffic|near me)\b", re.I)),
    ("own-data", re.compile(
        r"\bmy (?:calendar|schedule|email|e-mail|inbox|mail|notes?|journal|files?|documents?|vault|sessions?"
        r"|meetings?|appointments?|accounts?|portfolio|reminders?|to-?do list)\b"
        r"|\bvault\b"
        r"|\bwhat did (?:we|i) (?:decide|say|write|agree)\b|\bdo i have any (?:meetings?|appointments?|emails?)\b",
        re.I)),
    ("search", re.compile(r"\b(?:search|look up|look it up|google|browse)\b", re.I)),
    ("produce", re.compile(
        r"\b(?:write|draft|compose|generate)\b.{0,40}\b(?:script|code|program|function|email|e-mail|letter"
        r"|essay|report|document|one-liner|message)\b"
        r"|\b(?:python|javascript|bash|docker|sql|regex|debug(?:ging)?|compile|source code)\b", re.I)),
    ("depth", re.compile(
        r"\b(?:in detail|detailed|thorough(?:ly)?|step by step|walk me through|deep dive|analy[sz]e|analysis"
        r"|itinerary|pros and cons|implications|help me plan|help me write)\b", re.I)),
]

_UNSURE = re.compile(
    r"\b(?:real[- ]time|i (?:don't|do not|can't|cannot) (?:have access|access|browse|check|look|see your|know what)"
    r"|as of my (?:last|latest|knowledge|training)|my (?:knowledge|training) (?:cutoff|data)"
    r"|i'm not able to (?:access|check|browse)|i am not able to (?:access|check|browse))", re.I)

# ---- end of FROZEN block ----


def words_of(text):
    return re.sub(r"[^a-z0-9' ]", " ", (text or "").lower()).split()


def decide(text, has_ctx=False):
    """Rule stage. -> (decision, reason); decision is "junk", "escalate", "model" or "fragment".
    "fragment": a sentence that starts like overheard talk ("So the ... were over there."). It used to
    be junk, which kept Home Assistant's no-match reply and spoke it into the room. Now the
    model judges it, and Tier.answer() stays silent unless the model takes it as a request."""
    t = (text or "").strip()
    w = words_of(t)
    if not w:
        return "junk", "empty"
    plain = " ".join(w)
    plain = re.sub(r"^(?:hey |ok |okay )?jarvis\b\s*", "", plain).strip()
    if not plain:
        return "junk", "wake word only"
    if plain in GREETINGS or re.sub(r" jarvis$", "", plain) in GREETINGS:
        return "model", "greeting"
    n = len(plain.split())
    if has_ctx:
        if n < 1:
            return "junk", "empty"
    else:
        if n < 3:
            return "junk", "under 3 words"
        if _FRAGMENT_START.match(plain) and "?" not in t:
            return "fragment", "fragment"
    for name, rx in _ESCALATE_RULES:
        if rx.search(t):
            return "escalate", "rule:" + name
    if _ACTION.search(plain):
        return "junk", "action command (stays with Home Assistant)"
    if n > MAX_WORDS_SPOKEN:
        return "escalate", "rule:long"
    return "model", "no rule"


_NUM = r"(?:\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|sixty|hundred|thousand|half|quarter)\b)"
_OP = (r"\b(?:percent|times|divided|plus|minus|multiplied|split|tip|quarters? of|half of|thirds? of|double|triple"
       r"|squared|square root|average of|sum of|how much (?:do i need|is each|does each))\b")
_MATHY = re.compile(f"(?=.*{_NUM})(?=.*{_OP})", re.I)


def mathy(text):
    """True for a spoken arithmetic question (a number and an operation word)."""
    return bool(_MATHY.search(text or ""))


def sentinel(text):
    """What a (possibly partial) model reply says about routing.
    -> "ESCALATE" | "IGNORE" | "answer" | None (too little text to tell yet)."""
    s = re.sub(r"^[\s\"'*`.(\[]+", "", text or "").upper()
    for word in ("ESCALATE", "IGNORE"):
        if s.startswith(word):
            return word
        if word.startswith(s):          # "", "ESC", "IGN": could still become the sentinel
            return None
    return "answer"


def unsure(text):
    """True when a local answer admits it cannot know (the safety net behind the sentinel)."""
    return bool(_UNSURE.search(text or "")) or "ESCALATE" in (text or "")


_MD = re.compile(r"[*_`#>|]+|^\s*[-•]\s+|^\s*\d+[.)]\s+", re.M)
_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")


def clean_for_speech(text, max_sentences=3, max_chars=320):
    """Strip markdown and cap the length: a spoken answer is short. Cuts at a sentence end."""
    t = _MD.sub(" ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    parts = _SENT.split(t)
    out = ""
    for p in parts[:max_sentences]:
        if out and len(out) + 1 + len(p) > max_chars:
            break
        out = (out + " " + p).strip()
    if len(out) > max_chars:
        out = out[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "."
    return out


def speakable(text):
    """Rubric helper: (ok, why). Not ok = markdown left in, or too long to say comfortably."""
    if re.search(r"[*#`|]|^\s*[-•]\s|\n\s*\d+[.)]\s", text or "", re.M):
        return False, "markdown"
    if len(text or "") > 320 or len(_SENT.split((text or "").strip())) > 3:
        return False, "too long"
    return True, ""


class Context:
    """The last few spoken turns, whichever tier answered, so both tiers can follow "and Canada?".
    Kept in memory only, dropped after CTX_TTL_S without a turn."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.turns = collections.deque(maxlen=CTX_MAX_MSGS)
        self.last = None

    def live(self):
        if self.last is not None and self.clock() - self.last > CTX_TTL_S:
            self.turns.clear()
            self.last = None
        return bool(self.turns)

    def add(self, user, assistant, tier=""):
        self.live()
        self.turns.append(("user", user))
        self.turns.append(("assistant", assistant))
        self.last = self.clock()

    def messages(self):
        """Earlier turns as chat messages (local model)."""
        return [{"role": r, "content": t} for r, t in self.turns] if self.live() else []

    def claude_prompt(self, text):
        """The prompt for the bridge's stateless `claude -p` voice call, with earlier turns inlined."""
        if not self.live():
            return text
        lines = [("User: " if r == "user" else "You: ") + t for r, t in self.turns]
        return ("Earlier in this spoken conversation:\n" + "\n".join(lines) +
                "\n\nThe user now says: " + text)


def local_call(lm):
    """The `local` callable for Tier from a LocalModel: arithmetic gets a short think (0.7 s instead of
    0.25 s, 30/30 instead of 28/30 on the number set)."""
    def call(messages, think=False):
        return lm.ask(messages, thinking=think, max_tokens=600 if think else LOCAL_MAX_TOKENS)
    return call


def is_loopback(host):
    return host in ("127.0.0.1", "localhost", "::1")


class LocalModel:
    """Streaming chat completions against the local vLLM server. Loopback only."""

    def __init__(self, host=LOCAL_HOST, port=None, model=None, endpoints=None, probe=None, clock=time.monotonic):
        if not is_loopback(host):
            raise ValueError(f"local tier refuses a non-loopback model host: {host!r}")
        pinned = port is not None or "ECHO_LOCAL_PORT" in os.environ or "ECHO_LOCAL_MODEL" in os.environ
        self.host, self.clock, self.probe = host, clock, probe or self._answers
        if pinned:
            self.endpoints = [(port if port is not None else LOCAL_PORT, model or LOCAL_MODEL)]
        else:
            self.endpoints = list(endpoints or ENDPOINTS)
        self.port, self.model = self.endpoints[0]
        self._checked = -1e9

    def _answers(self, port) -> bool:
        try:
            conn = http.client.HTTPConnection(self.host, port, timeout=LOCAL_CONNECT_S)
            conn.request("GET", "/v1/models")
            ok = conn.getresponse().status == 200
            conn.close()
            return ok
        except OSError:
            return False

    def pick(self, force=False):
        """Choose the first endpoint that answers (re-checked every ENDPOINT_FRESH_S). None answering keeps the
        last choice, so ask() fails at once with a refused connection and the tier falls back to Claude."""
        if len(self.endpoints) > 1 and (force or self.clock() - self._checked >= ENDPOINT_FRESH_S):
            self._checked = self.clock()
            for port, model in self.endpoints:
                if self.probe(port):
                    self.port, self.model = port, model
                    break
        return self.port, self.model

    def ask(self, messages, max_tokens=LOCAL_MAX_TOKENS, temperature=0.3, logprobs=False,
            stop_on_sentinel=True, first_token_s=LOCAL_FIRST_TOKEN_S, total_s=LOCAL_TOTAL_S, thinking=False):
        """-> dict(text, sentinel, ttft, first_sentence, total, tokens, first_top). Raises OSError or
        TimeoutError when the server is down, slow to start (queued) or slow to finish."""
        self.pick()
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "stream": True,
                "stream_options": {"include_usage": True},
                # the server's default is thinking ON (0.6 s for a one-line answer instead of 0.25 s)
                "chat_template_kwargs": {"enable_thinking": bool(thinking)}}
        if logprobs:
            body.update(logprobs=True, top_logprobs=5)
        t0 = time.monotonic()
        conn = http.client.HTTPConnection(self.host, self.port, timeout=LOCAL_CONNECT_S)
        out = {"text": "", "sentinel": None, "ttft": None, "first_sentence": None, "total": None,
               "tokens": None, "first_top": None, "reasoning_chars": 0}
        try:
            try:
                conn.connect()
            except OSError:
                self._checked = -1e9   # the backend went away: look again on the next turn
                raise
            sock = conn.sock                    # http.client drops conn.sock on a "Connection: close" reply
            sock.settimeout(first_token_s)
            conn.request("POST", "/v1/chat/completions", json.dumps(body),
                         {"Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise OSError(f"local model HTTP {resp.status}: {resp.read(200)!r}")
            for raw in resp:
                now = time.monotonic() - t0
                if now > total_s:
                    raise TimeoutError(f"local model still talking after {total_s:.0f}s")
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    d = json.loads(data)
                except ValueError:
                    continue
                if d.get("usage"):
                    out["tokens"] = d["usage"].get("completion_tokens")
                for ch in d.get("choices") or []:
                    delta = ch.get("delta") or {}
                    out["reasoning_chars"] += len(delta.get("reasoning_content") or delta.get("reasoning") or "")
                    piece = delta.get("content") or ""
                    if not piece:
                        continue
                    if out["ttft"] is None:
                        out["ttft"] = now
                        sock.settimeout(total_s)
                        lp = ((ch.get("logprobs") or {}).get("content") or [{}])[0].get("top_logprobs")
                        if lp:
                            out["first_top"] = [(x.get("token"), x.get("logprob")) for x in lp]
                    out["text"] += piece
                    if out["first_sentence"] is None and len(out["text"]) >= 20 and \
                            re.search(r"[.!?](\s|$)", out["text"]):
                        out["first_sentence"] = now
                    if out["sentinel"] in (None,):
                        s = sentinel(out["text"])
                        if s is not None:
                            out["sentinel"] = s
                            if stop_on_sentinel and s != "answer":
                                out["total"] = now
                                return out      # closing the connection aborts the generation
        finally:
            conn.close()
        out["total"] = time.monotonic() - t0
        if out["sentinel"] is None:
            out["sentinel"] = sentinel(out["text"] + " ") or "answer"
        return out


def tcp_probe(host=PROBE_HOST, port=443, timeout=PROBE_TIMEOUT_S):
    """DNS + TCP connect inside a hard wall-clock limit (a dead resolver can block getaddrinfo for
    many seconds, so the lookup runs in a thread). Sends no data. -> (ok, seconds)."""
    box = {}

    def run():
        try:
            s = socket.create_connection((host, port), timeout=timeout)
            s.close()
            box["ok"] = True
        except OSError:
            box["ok"] = False

    t0 = time.monotonic()
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    return bool(box.get("ok")), time.monotonic() - t0


class ClaudeHealth:
    """Is Claude worth trying right now? A cached reachability probe plus a circuit breaker that a
    failed or timed-out Claude call opens for BREAKER_S."""

    def __init__(self, probe=tcp_probe, clock=time.monotonic):
        self.probe, self.clock = probe, clock
        self.ok = None
        self.checked = None
        self.broken_until = 0.0
        self.last_notice = None
        self.net_ok = None           # the last probe result alone (a Claude failure does not change it)
        self.bg = False              # a background thread keeps the probe fresh: online() never probes inline
        self.on_change = None        # called (no args) after a background probe

    def notice_text(self):
        return OFFLINE_NOTICE if self.net_ok is False else CLAUDE_DOWN_NOTICE

    def refresh(self):
        self.ok = self.net_ok = bool(self.probe()[0])
        self.checked = self.clock()
        return self.ok

    def online(self):
        now = self.clock()
        if now < self.broken_until:
            return False
        if self.checked is None or (not self.bg and now - self.checked > PROBE_FRESH_S):
            self.refresh()
        return bool(self.ok)

    def start_background(self, every=PROBE_EVERY_S):
        """Probe every `every` s in a daemon thread. A Claude failure (breaker) is not undone by a probe."""
        if self.bg:
            return
        self.bg = True

        def loop():
            while True:
                time.sleep(every)
                try:
                    up = bool(self.probe()[0])
                    self.net_ok = up
                    if self.clock() >= self.broken_until:
                        self.ok = up
                    self.checked = self.clock()
                    if self.on_change:
                        self.on_change()
                except Exception:
                    pass
        threading.Thread(target=loop, name="echo-claude-probe", daemon=True).start()

    def mark_failure(self):
        self.broken_until = self.clock() + BREAKER_S
        self.ok = False
        self.checked = self.clock()

    def mark_ok(self):
        self.broken_until = 0.0
        self.ok = True
        self.checked = self.clock()
        self.last_notice = None       # the next outage is announced again

    def notice_due(self):
        """True once per outage, and again every NOTICE_EVERY_S while it lasts."""
        now = self.clock()
        if self.last_notice is None or now - self.last_notice > NOTICE_EVERY_S:
            self.last_notice = now
            return True
        return False


def vllm_busy(host=LOCAL_HOST, port=LOCAL_PORT, slots=2, timeout=0.3):
    """True when every generation slot of the local server is taken (a voice turn would queue behind
    worker tasks: measured 2.1-2.4 s to the first token behind two 300-token requests, 0.20 s with one
    slot free). Reads vLLM's /metrics (4 ms). Any error counts as not busy; ask() has its own timeout."""
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", "/metrics")
        body = conn.getresponse().read().decode("utf-8", "replace")
        conn.close()
        run = sum(float(m) for m in re.findall(r"^vllm:num_requests_running\{[^}]*\} ([0-9.]+)", body, re.M))
        wait = sum(float(m) for m in re.findall(r"^vllm:num_requests_waiting\{[^}]*\} ([0-9.]+)", body, re.M))
        return run >= slots or wait > 0
    except (OSError, ValueError):
        return False


def lease_held(path=LEASE_FILE, now=None):
    """True while someone holds the lease on the local model."""
    try:
        with open(path) as f:
            d = json.load(f)
        return float(d["expires"]) > (time.time() if now is None else now)
    except (OSError, ValueError, KeyError, TypeError):
        return False


Result = collections.namedtuple("Result", "tier speech reason notice ms ttft", defaults=(None,))
# tier: "local" | "claude" | "none" (junk: the caller keeps today's reply) | "off" | "error"


def not_addressed(res):
    """True when the listener must say nothing at all instead of Home Assistant's error: the model judged the
    turn overheard talk (IGNORE), or the turn was a fragment and the model could not judge it (down, busy, lease
    held, timed out). Rule junk (under 3 words, action command) is NOT this: the caller keeps Home Assistant's
    reply for those, so a real device command that failed is still reported."""
    if res is None or getattr(res, "tier", None) != "none":
        return False
    why = str(getattr(res, "reason", "") or "")
    return "model: IGNORE" in why or why.startswith("fragment")


class Tier:
    """Routes one spoken turn. `local(messages, think) -> dict` and `claude(prompt, deadline_s) -> str` are
    injected (the listener passes LocalModel().ask and its bridge call), so tests run with fakes."""

    def __init__(self, local, claude, health=None, ctx=None, lease=lease_held, clock=time.monotonic,
                 log=None, enabled=None, busy=None, chat=None):
        self.local, self.claude = local, claude
        self.busy = busy or (lambda: False)        # the listener passes vllm_busy
        self.health = health or ClaudeHealth(clock=clock)
        self.ctx = ctx or Context(clock=clock)
        self.lease, self.clock, self.log = lease, clock, log
        self.enabled = ENABLED if enabled is None else enabled
        self.chat = CHAT_ENABLED if chat is None else chat     # step 2: unmatched speech
        self._ttft = None
        self.last = None              # last Result, for status()

    def start_background(self):
        self.health.start_background()
        self.health.on_change = self.write_status

    def status(self):
        """A small dict the overlay or a script can show: is the tier on, is Claude reachable, what was
        the last routed turn. No transcript."""
        h = self.health
        now = self.clock()
        r = self.last
        return {"enabled": bool(self.enabled), "chat": bool(self.chat), "claude_up": h.ok,
                "net_up": h.net_ok, "breaker_s": max(0, round(h.broken_until - now)),
                "lease_held": bool(RESPECT_LEASE and self.lease()),
                "last_tier": r.tier if r else None, "last_reason": r.reason if r else None,
                "last_ms": round(r.ms) if r else None, "ts": round(time.time(), 3)}

    def write_status(self, path=None):
        path = path or STATUS_PATH
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.status(), f)
            os.replace(tmp, path)
        except Exception:
            pass

    # -- the two tiers ---------------------------------------------------------------
    def _ask_local(self, text, offline):
        msgs = [{"role": "system", "content": SYSTEM_OFFLINE if offline else SYSTEM}]
        msgs += self.ctx.messages() + [{"role": "user", "content": NAME.shown(text)}]
        r = self.local(msgs, mathy(text))      # (messages, think): think briefly on arithmetic
        self._ttft = r.get("ttft")
        s = r.get("sentinel") or sentinel((r.get("text") or "") + " ") or "answer"
        return s, clean_for_speech(r.get("text") or "")

    def _ask_claude(self, text, raw=False):
        """raw: a "Claude, ..." turn keeps the bridge's answer as it is (today's behaviour while Claude is up)."""
        try:
            reply = self.claude(self.ctx.claude_prompt(text), CLAUDE_DEADLINE_S)
        except Exception:
            self.health.mark_failure()
            return None
        reply = str(reply or "").strip() if raw else clean_for_speech(str(reply or ""), max_sentences=4, max_chars=480)
        if not reply:
            self.health.mark_failure()
            return None
        self.health.mark_ok()
        return reply

    # -- routing -----------------------------------------------------------------------
    def answer(self, text, force=None):
        """force="claude": the user said "Claude, ..." (go to Claude unless it is down)."""
        t0 = self.clock()

        def done(tier, speech, reason, notice=False):
            plain = speech
            if notice and speech and tier == "local":
                speech = self.health.notice_text() + " " + speech
            res = Result(tier, speech, reason, notice, (self.clock() - t0) * 1000,
                         None if self._ttft is None else self._ttft * 1000)
            self.last = res
            if tier in ("local", "claude"):
                self.ctx.add(text, plain, tier)       # the notice is not part of the conversation
            if self.log:
                try:
                    self.log(res, text)
                except Exception:
                    pass
            return res

        self._ttft = None
        if not self.enabled:
            return done("off", "", "kill switch")
        if force != "claude" and not self.chat:
            return done("off", "", "chat switch")
        decision, why = ("escalate", "asked for Claude") if force == "claude" else \
            decide(text, has_ctx=self.ctx.live())
        if decision == "junk":
            return done("none", "", why)
        online = self.health.online()

        if decision == "fragment":
            # The IGNORE check is required before anything is spoken. No check possible (lease held, both slots
            # busy, the model down or slow) = silence: no Claude call and no Home Assistant reply for overheard talk.
            if online and RESPECT_LEASE and self.lease():
                return done("none", "", "fragment, lease held: silent")
            if online and self.busy():
                return done("none", "", "fragment, local busy: silent")
            try:
                s, speech = self._ask_local(text, offline=not online)
            except Exception as e:
                return done("none", "", f"fragment, local failed ({type(e).__name__}): silent")
            if s == "IGNORE":
                return done("none", "", "fragment, model: IGNORE")
            if s == "answer" and speech and not (online and unsure(speech)):
                return done("local", speech, why if online else "fragment, offline",
                            notice=not online and self.health.notice_due())
            if not online:
                return done("local", OFFLINE_CANT, "fragment, offline, model: ESCALATE", notice=False)
            decision, why = "escalate", "fragment, " + ("model: ESCALATE" if s == "ESCALATE" else "model: unsure")

        if decision == "model" and online and RESPECT_LEASE and self.lease():
            decision, why = "escalate", "lease held"
        if decision == "model" and online and self.busy():
            decision, why = "escalate", "local busy"

        if decision == "model":
            try:
                s, speech = self._ask_local(text, offline=not online)
            except Exception as e:
                if online:
                    reply = self._ask_claude(text)
                    if reply:
                        return done("claude", reply, f"local failed ({type(e).__name__})")
                return done("error", BOTH_DOWN, f"local failed ({type(e).__name__})")
            if s == "IGNORE":
                return done("none", "", "model: IGNORE")
            if s == "answer" and speech and not (online and unsure(speech)):
                return done("local", speech, why if online else "offline", notice=not online and self.health.notice_due())
            if not online:      # ESCALATE with no Claude to escalate to
                return done("local", OFFLINE_CANT, "offline, model: ESCALATE", notice=False)
            why = "model: ESCALATE" if s == "ESCALATE" else "model: unsure"

        # escalate
        if online:
            reply = self._ask_claude(text, raw=force == "claude")
            if reply:
                return done("claude", reply, why)
            why += ", Claude failed"
        try:
            s, speech = self._ask_local(text, offline=True)
        except Exception as e:
            return done("error", BOTH_DOWN, why + f", local failed ({type(e).__name__})")
        if s == "IGNORE":
            return done("none", "", why + ", model: IGNORE")
        if s != "answer" or not speech:
            return done("local", OFFLINE_CANT, why + ", offline")
        return done("local", speech, why + ", offline", notice=self.health.notice_due())


LOG_MAX_BYTES = 1024 * 1024     # the jsonl log rolls to <path>.1 past this (one old copy kept): ~8000 turns each


def jsonl_logger(path=LOG_PATH, with_text=False, max_bytes=None):
    """One line per routed turn: time, tier, reason, ms, reply length. No transcript unless asked."""
    cap = LOG_MAX_BYTES if max_bytes is None else max_bytes

    def write(res, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) > cap:
                os.replace(path, path + ".1")
        except OSError:
            pass
        row = {"ts": round(time.time(), 3), "tier": res.tier, "reason": res.reason,
               "ms": round(res.ms), "chars": len(res.speech), "notice": res.notice,
               "words": len(words_of(text))}
        if res.ttft is not None:
            row["ttft_ms"] = round(res.ttft)
        if with_text:
            row["text"] = text
        with open(path, "a") as f:
            f.write(json.dumps(row) + "\n")
    return write


def build(claude, with_text=False):
    """The listener's Tier: the real local model (loopback), vLLM slot check, one log line per routed turn
    and a status file after each. `claude(prompt, deadline_s) -> str` is the listener's bridge call."""
    jl = jsonl_logger(with_text=with_text)
    box = {}

    def log(res, text):
        try:
            jl(res, text)
        finally:
            box["tier"].write_status()
    t = Tier(local_call(LocalModel()), claude, busy=vllm_busy, log=log)
    box["tier"] = t
    return t
