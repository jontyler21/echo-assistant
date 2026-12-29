"""The Echo's brain. Every request goes to the local model, which picks actions; the listener's existing
code carries them out (echo_actions.py). The old lanes stay as the backup.

  decide()   one model call -> a list of Call(name, args). The model must always choose a tool: plain talk is the
             tool `answer`, words not meant for the assistant are `ignore`, so it can never just claim an action.
             What the model was unsure about is judged again by its wording (echo_addressed.py), so overheard talk stays unanswered.
  check()    turns the raw calls into valid ones or raises Bad (unknown tool, missing or wrong arguments).
  word()     a second call that words an answer from data an action returned (weather, reminders ...).

The instructions and the tools never change between requests, so the server reads them once and reuses them; what
changes (time, what is playing, timers) goes in with the request. Loopback only, standard library only.
Switch: ECHO_BRAIN=on (default off: the listener then works exactly as before).
"""
import datetime as dt
import json
import os
import re

import echo_addressed
import echo_local_tier
from echo_wakename import NAME
import voice_commands

ENABLED = os.environ.get("ECHO_BRAIN", "off").strip().lower() in ("1", "on", "true", "yes")
TIMEOUT_S = float(os.environ.get("ECHO_BRAIN_TIMEOUT_S", "4"))        # one decision; slower = the old lanes answer
WORD_TIMEOUT_S = float(os.environ.get("ECHO_BRAIN_WORD_TIMEOUT_S", "5"))
MAX_CALLS = 4                 # actions in one request
MAX_TOKENS = 260
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
APPS = {"youtube tv": "yttv", "youtube": "youtube", "netflix": "netflix", "prime video": "prime", "disney plus": "disney",
        "peacock": "peacock", "apple tv": "appletv", "spotify": "spotify"}

# phrases the existing code already understands word for word: rarely used features, reached through one tool
FEATURES = {
    "show art": "show paintings on the screen", "stop art": "stop showing paintings",
    "what painting is this": "name the painting that was on screen", "tell me about this painting": "its story",
    "show me more by this artist": "another painting by the same artist",
    "play the messages": "play recorded household messages", "clear the messages": "delete them",
    "say that again": "repeat the last reply",
    "turn on privacy mode": "cover the living room camera", "turn off privacy mode": "uncover it",
    "where is the dog": "where the dog is now", "dog activity": "what the dog has been doing",
    "pause the dog watcher": "no dog clips or alerts", "resume the dog watcher": "dog clips and alerts again",
    "keep the TV volume steady": "soften loud commercials", "stop keeping the TV volume steady": "end that",
    "show the video": "show the playing Spotify video", "hide the video": "back from the Spotify video",
    "is the dog on the bed": "whether it is", "claude sessions": "only when they ask what the Claude sessions are doing",
    "stop listening for follow-ups": "close the mic after each answer",
}


def _t(name, desc, props=None, req=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(req)}}}


def _e(*v, d=""):
    return {"type": "string", "enum": list(v), **({"description": d} if d else {})}


def _s(d=""):
    return {"type": "string", **({"description": d} if d else {})}


_I = {"type": "integer"}
TOOLS = [
    _t("answer", "Say something yourself: general knowledge, cooking facts, conversions, maths, jokes, small talk, what you can do, or one short "
       "question back when a clear request is missing a detail. Never for something you did or will do.",
       {"text": _s("one or two short spoken sentences")}, ["text"]),
    _t("ignore", "The words are not meant for you: people talking to each other, the TV, a stray word or half a sentence."),
    _t("weather", "Outdoor weather now and the forecast for up to a week.", {"question": _s("what they want to know, with the day")}, ["question"]),
    _t("timer", "Kitchen timers. set: start one (two timers in one sentence: call this twice, each with its name). add: more time on a running one. cancel, cancel_all, left (time left), stop_ringing.",
       {"action": _e("set", "add", "cancel", "cancel_all", "left", "stop_ringing"), "seconds": _I, "name": _s("label, only if they gave one")}, ["action"]),
    _t("reminder", "Spoken reminders at a time of day. set needs text; when, if they gave a time. cancel needs text: words from the reminder.",
       {"action": _e("set", "list", "cancel", "cancel_all"), "text": _s("what to do, without 'remind me'"),
        "when": _s("as spoken: at 4:15 pm, tomorrow at 8 am, in 2 hours")}, ["action"]),
    _t("calendar", "The family calendar. day: one day. week. next: the next event. find: when is a named event. show: put it on the screen.",
       {"action": _e("day", "week", "next", "find", "show"), "day": _e("today", "tomorrow", *DAYS), "title": _s("event to find")}, ["action"]),
    _t("shopping_list", "The shopping list. They may only mention that something ran out.",
       {"action": _e("add", "remove", "read", "clear"), "items": {"type": "array", "items": {"type": "string"}}}, ["action"]),
    _t("music", "Music and podcasts on this speaker (Spotify), also 'the latest episode of' a show. play starts the thing in query, or something fitting a mood; resume "
       "continues; sleep: stop the music after some time ('turn the music off in twenty minutes'), with seconds.",
       {"action": _e("play", "pause", "resume", "next", "previous", "now_playing", "sleep"), "query": _s("artist, song, album, playlist, podcast or mood"),
        "seconds": _I}, ["action"]),
    _t("volume", "Loudness of this speaker.", {"action": _e("up", "down", "set"), "level": {"type": "integer", "description": "1 to 15, for set"}}, ["action"]),
    _t("tv", "The living room TV. open: an app. play: a named show, film or channel, with its app. power_on also for a plain 'turn on the TV'.",
       {"action": _e("power_on", "power_off", "pause", "play_pause", "volume_up", "volume_down", "mute", "home", "back", "ok", "open", "play"),
        "app": _e(*APPS), "title": _s("show, film or channel"),
        "box": _e("tv", "google tv box", d="only if they name the onn or Google TV box")}, ["action"]),
    _t("cooking", "Recipe mode on the screen. start: a dish. Then next, back, repeat, ingredients, question (about this recipe), stop.",
       {"action": _e("start", "next", "back", "repeat", "ingredients", "question", "stop"), "text": _s("the dish, or the question")}, ["action"]),
    _t("home", "The thermostat, the temperature inside, lights, and the scenes good night, movie mode and bright lights, through Home Assistant. Call it for lights too: it says so when none is set up.",
       {"command": _s("one plain command, such as: turn off the kitchen light. good night. set the main floor to 70 degrees. what is the temperature inside")}, ["command"]),
    _t("note", "Sticky notes on the dashboard. add: only when they ask you to leave, make or write a note; text is their message, word for word. read: all of them. "
       "find: the notes about something ('what did I note about X'). clear.",
       {"action": _e("add", "read", "find", "clear"), "text": _s()}, ["action"]),
    _t("message", "Record a spoken message for someone in the house; they say it next.", {"to": _s("name")}),
    _t("listen_for", "Tell them when a sound happens or stops, such as the dryer buzzer or popcorn.", {"phrase": _s("tell me when the dryer buzzes")}, ["phrase"]),
    _t("news", "News headlines, or the latest on one topic or show.", {"topic": _s("empty for the headlines")}),
    _t("show", "Change the page on this screen.", {"page": _e("home", "claude", "calendar")}, ["page"]),
    _t("feature", "Other things this speaker can do. " + " ".join(f"{k}: {v}." for k, v in FEATURES.items()), {"phrase": _e(*FEATURES)}, ["phrase"]),
    _t("clock", "The time and date now, here or in another place.", {"place": _s("city or country, empty for here"), "timezone": _s("its IANA name, such as Asia/Tokyo")}),
    _t("web_search", "Look something up on the web: anything that changes or that you cannot know (not fixed facts such as distances), such as scores, schedules, prices, opening hours, "
       "release dates, who holds an office now, or the weather in another city.",
       {"query": _s("search words, with names, and the date when it matters"), "question": _s("the full question, understandable on its own")}, ["query", "question"]),
    _t("ask_claude", "Ask Claude, a stronger assistant, for long writing, planning, detailed analysis or explanations. It cannot see the web or the user's data.",
       {"question": _s("the full question, understandable on its own")}, ["question"]),
]
NAMES = {t["function"]["name"]: t["function"]["parameters"] for t in TOOLS}

SYSTEM = NAME.call(
    "You are Jarvis, the voice assistant in a kitchen, on a small smart speaker with a screen. Each user message is a speech transcript, "
    "so words can be misheard; go by what was most likely said. You always reply by calling tools.\n"
    "- To do something, call its tool. When a sentence holds two requests, call two tools, in order; never drop one.\n"
    "- Use the conversation and the [state] line to understand short follow-ups such as 'and tomorrow?', 'cancel it', 'skip this one'. If they "
    "already say what is meant, act; do not ask.\n"
    "- Everyday facts, cooking measures, conversions and maths: answer yourself, correctly. Do not send those to Claude.\n"
    "- People also hint: 'we're out of milk' means add milk to the shopping list; 'it's too loud' means turn it down.\n"
    "- The microphone also picks up the TV and people talking to each other. If the words neither ask you for anything nor tell you to do "
    "something, call ignore. A remark that something happens at some time, or something said to another person ('hand me that', 'did you ...'), is not a request: "
    "set timers, reminders and notes only when they ask for one. When you cannot tell what a scrap of speech means, call ignore; never ask 'what do you mean'.\n"
    "- Neither you nor Claude can see their email, files, projects or accounts. Asked to look something up in one of those, say in one short "
    "sentence, with answer, that you can't see it.\n"
    "- Mention the date, the time or a holiday only when they ask about it.\n"
    "- The state line says how the words reached you. 'they just said your name': most likely for you. 'open microphone, nobody said your name': often people talking to each "
    "other; act only on a clear command or question to an assistant, or a clear follow-up to what you just said, and call ignore for plans, opinions and remarks.\n"
    "- Never say you did something unless you called its tool."
)
WEB_SYSTEM = NAME.call(
    "You are Jarvis, a voice assistant. Answer the user's question from the web search results given, in one or two short spoken sentences. Use only what the results say. "
    "Mind the dates: today's date is in the state line. If they asked about a certain day and the results only show another day, say what they do show and its day. If the results do not "
    "answer it, say you could not find it. Plain words, no lists, no markdown, no web addresses."
)
WORD_SYSTEM = NAME.call(
    "You are Jarvis, a voice assistant. Answer the user's question from the data given, in one to three short spoken sentences. Use only facts "
    "in the data; if it does not hold the answer, say so. Plain words, no lists, no markdown. Round temperatures to whole degrees and leave out "
    "the unit. Say days by name."
)


NAMED, OPEN_MIC = "they just said your name", "open microphone, nobody said your name"


class Bad(Exception):
    """The model's choice cannot be used (the listener then asks again once, or uses the old lanes)."""


class Call:
    __slots__ = ("name", "args")

    def __init__(self, name, args=None):
        self.name, self.args = name, args or {}

    def __repr__(self):
        return f"{self.name}({', '.join(f'{k}={v!r}' for k, v in self.args.items())})"

    def __eq__(self, o):
        return isinstance(o, Call) and (self.name, self.args) == (o.name, o.args)


NEEDS = {("timer", "set"): "seconds", ("timer", "add"): "seconds", ("reminder", "set"): "text", ("calendar", "find"): "title",
         ("shopping_list", "add"): "items", ("shopping_list", "remove"): "items", ("music", "play"): "query", ("music", "sleep"): "seconds",
         ("volume", "set"): "level", ("tv", "open"): "app", ("tv", "play"): "title", ("cooking", "start"): "text",
         ("cooking", "question"): "text", ("note", "add"): "text", ("note", "find"): "text"}
ASK = {("timer", "set"): "For how long?", ("timer", "add"): "Add how long?", ("reminder", "set"): "Remind you to do what?",
       ("shopping_list", "add"): "What should I add?", ("shopping_list", "remove"): "What should I take off the list?",
       ("tv", "open"): "Which app?", ("tv", "play"): "What should I put on?", ("cooking", "start"): "What are we cooking?",
       ("volume", "set"): "What level, one to eight?", ("note", "find"): "Which note?"}


def check(name, raw):
    """One raw tool call -> Call with clean arguments, or Bad. A missing detail becomes a question to the user."""
    spec = NAMES.get(name)
    if spec is None:
        raise Bad(f"unknown tool {name!r}")
    try:
        a = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except (ValueError, TypeError):
        raise Bad(f"{name}: arguments are not JSON")
    if not isinstance(a, dict):
        raise Bad(f"{name}: arguments are not an object")
    out = {}
    for k, v in a.items():
        p = spec["properties"].get(k)
        if p is None or v is None or v == "" or v == []:
            continue
        if p["type"] == "integer":
            try:
                v = int(round(float(v)))
            except (TypeError, ValueError):
                raise Bad(f"{name}: {k}={v!r} is not a number")
        elif p["type"] == "array":
            v = [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]
        else:
            v = " ".join(str(v).split())
            if "enum" in p and v not in p["enum"]:
                low = {e.lower(): e for e in p["enum"]}
                if v.lower() not in low:
                    raise Bad(f"{name}: {k}={v!r} is not allowed")
                v = low[v.lower()]
        out[k] = v
    act = out.get("action")
    need = NEEDS.get((name, act))
    if need and not out.get(need):
        if (name, act) in ASK:
            return Call("answer", {"text": ASK[(name, act)]})
        if (name, act) == ("music", "play"):
            return Call("music", {"action": "resume"})
        raise Bad(f"{name} {act}: no {need}")
    for k in spec["required"]:
        if k not in out:
            raise Bad(f"{name}: no {k}")
    if out.get("seconds") is not None and not 0 < out["seconds"] <= 24 * 3600:
        raise Bad(f"{name}: {out['seconds']} seconds")
    return Call(name, out)


# A spoken answer that claims an action. Only `answer` can say these, and it does nothing: refuse it.
_CLAIM = re.compile(
    r"^(?:(?:ok(?:ay)?|sure|done|got it|alright)[,.!]? )?(?:i(?:'ve| have|'ll| will|'m| am)? (?:just |now )?(?:added|adding|add|set|setting|turned|turning|turn|"
    r"paused|pausing|pause|played|playing|play|started|starting|start|stopped|stopping|stop|skipped|skipping|skip|cancell?ed|cancell?ing|cancel|"
    r"removed|removing|remove|remind|reminded|saved|saving|save|opened|opening|open|put|dimmed|dimming|dim|lowered|lower|raised|raise|muted|mute)\b"
    r"|(?:added|turned|turning|paused|pausing|playing|skipping|skipped|cancell?ed|removed|opening|opened|muted|dimmed|saved|timer set|reminder set)\b)", re.I)


def claims(text):
    return bool(_CLAIM.match((text or "").strip()))


def finish(calls):
    """The whole list: ignore wins only when alone, at most MAX_CALLS, no invented action claims."""
    acts = [c for c in calls if c.name != "ignore"]
    if not acts:
        return [Call("ignore")]
    real = [c for c in acts if c.name != "answer"]
    for c in acts:
        if c.name == "answer" and claims(c.args["text"]):
            if not real:
                raise Bad("claimed an action without doing it: " + c.args["text"][:60])
            acts = [x for x in acts if x is not c]       # the action's own confirmation says it
    return acts[:MAX_CALLS]


def state_line(now=None, facts=()):
    """What is going on, in one line. facts: short phrases from the listener ('music playing: ...')."""
    now = now or dt.datetime.now()
    return f"[state: {now:%A}, {now:%B} {now.day}, {now.year}, {now:%I:%M %p}".replace(" 0", " ") + "".join("; " + f for f in facts) + "]"


def messages(text, history=(), now=None, facts=()):
    return [{"role": "system", "content": SYSTEM}, *history, {"role": "user", "content": f"{state_line(now, facts)}\n{NAME.shown(text)}"}]


def parse(reply):
    """A chat completion -> the list of Calls."""
    m = reply["choices"][0]["message"]
    raw = m.get("tool_calls") or []
    if not raw:
        text = (m.get("content") or "").strip()
        if not text or claims(text):
            raise Bad("no tool was called" + (": " + text[:60] if text else ""))
        return [Call("answer", {"text": text})]
    return finish([check(c["function"]["name"], c["function"].get("arguments")) for c in raw])


# "... and turn the lights off": a second request in the same sentence
_SECOND = re.compile(r"(?:\b(?:and|then|also|plus)\b|[,;])\s+(?:then |also |please |can you |could you )*(?:turn|set|add|remind|play|pause|stop|skip|switch|dim|put|tell|open|start|cancel|read|show|leave|"
                     r"save|mute|make|give|check|change|find|look up|what|what's|how|how's|is|are|do|does|will|when|who)\b", re.I)


def decide(post, text, history=(), now=None, facts=(), named=False):
    """named: the name was said in the same breath, and is not in `text` any more."""
    return exact_times(text, choose(post, text, history, now, facts, named))


def choose(post, text, history=(), now=None, facts=(), named=False):
    calls, p_ignore = _decide(post, text, history, now, facts)
    if p_ignore is not None and not named and overhearing(text, history, facts):
        score = echo_addressed.remark(text, p_ignore, calls[0].name)
        if calls[0].name == "ignore" and score < echo_addressed.ASK_BELOW:
            try:      # only something to do counts: it always finds something to say
                again, _ = _decide(post, text, history, now, [NAMED, *(f for f in facts if f != OPEN_MIC)])
                calls = calls if again[0].name in ("answer", "ask_claude") else again
            except (Bad, OSError):
                pass
        elif calls[0].name != "ignore" and score > echo_addressed.IGNORE_ABOVE:
            return [Call("ignore", {"instead_of": calls[0].name})]
    if len(calls) == 1 and calls[0].name not in ("ignore", "answer", "ask_claude", "web_search") and _SECOND.search(text):
        try:      # was a second request dropped? Only a fuller answer that keeps the first choice counts.
            more, _ = _decide(post, text + "\n(Check: if this sentence holds two separate requests, call a tool for each one, in order.)", history, now, facts)
            if len(more) > 1 and more[0].name == calls[0].name:
                return more
        except (Bad, OSError):
            pass
    return calls


def overhearing(text, history=(), facts=()):
    """Could these words be for somebody else? Not after a tap, not with the name in them, and not right after the assistant asked something:
    "yeah, the one he likes" is then an answer, and the model, which sees the question, decides alone."""
    if NAMED in facts or re.search(r"\bjarvis\b", text, re.I):
        return False
    last = history[-1] if history else {}
    return not (last.get("role") == "assistant" and str(last.get("content") or "").rstrip().endswith("?"))


_UNITS = {"h": 3, "m": 2, "s": 1}
_UNIT = re.compile(r"(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)")
TIMED = {("timer", "set"), ("timer", "add"), ("music", "sleep")}


def durations(text):
    """The lengths of time in a sentence, in seconds, in order: "ten minutes and then half an hour" -> [600, 1800]."""
    words, out, i = [w for w in voice_commands.normalize(text).split() if w not in ("more", "extra")], [], 0
    while i < len(words):
        for j in range(min(len(words), i + 9), i, -1):
            span = words[i:j]
            units = [_UNITS[w[0]] for w in span if _UNIT.fullmatch(w)]
            # one length goes from large to small (an hour and ten minutes); ten minutes and five minutes are two
            if not units or any(a <= b for a, b in zip(units, units[1:])) or (j < len(words) and _UNIT.fullmatch(words[j])):
                continue
            if (sec := voice_commands.parse_timer_duration(" ".join(span))) and sec > 1:         # "a second timer", "wait a second"
                out.append(sec)
                i = j
                break
        else:
            i += 1
    return out


def exact_times(text, calls):
    """Small models choose the right action and then get the sum wrong: "twenty minutes" became 20 or 120 seconds. The words say how long, so
    a length that nobody said is replaced by the one that was, as long as it is clear which one belongs to which action."""
    timed = [c for c in calls if (c.name, c.args.get("action")) in TIMED and c.args.get("seconds")]
    said = durations(text)
    if len(said) != len(timed) or re.search(r"\d:\d\d", text):       # 2:30 may be a length or a time of day
        return calls
    wrong = []
    for c in timed:
        if c.args["seconds"] in said:
            said.remove(c.args["seconds"])
        else:
            wrong.append(c)
    for c, sec in zip(wrong, said):
        c.args["seconds"] = sec
    return calls


_no_logprobs = False           # a model server of the user's own that refuses the question for them


def _decide(post, text, history=(), now=None, facts=()):
    """post(body) -> the server's JSON (injected; see poster()). One retry after an unusable choice. -> (calls, how likely `ignore` was or None)"""
    msgs = messages(text, history, now, facts)
    err = None
    for attempt in range(2):
        body = dict(messages=msgs, tools=TOOLS, tool_choice="required", temperature=0.0 if attempt == 0 else 0.4, max_tokens=MAX_TOKENS,
                    chat_template_kwargs={"enable_thinking": False})
        reply = _post(post, body)
        try:
            return parse(reply), echo_addressed.lean(reply)
        except Bad as e:
            err = e
            msgs = msgs[:-1] + [{"role": "user", "content": msgs[-1]["content"] + f"\n(Your last choice could not be used: {e}. Choose again.)"}]
    raise err


def _post(post, body):
    """Asks for the probabilities too, unless this server has refused them before."""
    global _no_logprobs
    if _no_logprobs:
        return post(body)
    try:
        return post({**body, "logprobs": True, "top_logprobs": 20})
    except OSError as e:
        if not re.match(r"HTTP 4\d\d", str(e)):
            raise
        reply = post(body)
        _no_logprobs = True             # only now: the same request without them was fine
        return reply


def word(post, question, data, now=None, system=WORD_SYSTEM):
    """Words an answer to `question` from `data` (text). -> speech, or '' when the reply is unusable."""
    body = dict(messages=[{"role": "system", "content": system},
                          {"role": "user", "content": f"{state_line(now)}\nData:\n{data}\n\nQuestion: {question}"}],
                temperature=0.0, max_tokens=140, chat_template_kwargs={"enable_thinking": False})
    r = post(body)["choices"][0]
    if r.get("finish_reason") == "length":
        return ""
    return echo_local_tier.clean_for_speech(r["message"].get("content") or "", max_sentences=3, max_chars=380)


def poster(lm, timeout=None):
    """post(body) against the local model `lm` (echo_local_tier.LocalModel: picks the endpoint, loopback only)."""
    import http.client

    def post(body):
        port, model = lm.pick()
        c = http.client.HTTPConnection(lm.host, port, timeout=timeout or TIMEOUT_S)
        try:
            c.request("POST", "/v1/chat/completions", json.dumps({"model": model, **body}), {"Content-Type": "application/json"})
            r = c.getresponse()
            d = r.read()
            if r.status != 200:
                raise OSError(f"HTTP {r.status}: {d[:120]!r}")
            return json.loads(d)
        finally:
            c.close()
    return post
