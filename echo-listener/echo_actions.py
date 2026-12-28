"""Carries out what echo_brain chose, with the listener's existing code.

turn(lis, text, log) -> True when the request was handled here, False when the old lanes should handle it (brain off, model
down, slow or undecided). Nothing is spoken twice: while actions run, whatever the existing code would say is collected, and
one reply is spoken at the end. A reply only ever comes from the code that did the action, from real data, or from `answer`
(which echo_brain refuses when it claims an action).
"""
import asyncio
import contextvars
import datetime as dt
import http.client
import json
import os
import re
import threading
import time
import urllib.request
import zoneinfo

import echo_brain as B
import echo_ears
import echo_lists
import echo_local_tier
import echo_lookup
import echo_news
import echo_notes
import echo_tv
import echo_weather

HEARD = os.path.expanduser(os.environ.get("ECHO_HEARD_LOG", "~/.local/state/echo-listener/heard.jsonl"))
KEEP_DAYS = 90
BUSY_TIMEOUT_S = 2.0          # the model is working for someone else: wait this long at most, then the old lanes
WARM_CHECK_S = 15.0           # look this often whether the model server was restarted
WARM_FRESH_S = 300.0          # instructions used this recently are taken to be still in the model's cache
WARM_TIMEOUT_S = 30.0         # a processor without a graphics card needs this long for the first read
CLAUDE_FAIL = "Sorry, I could not reach Claude for that."
WRONG = re.compile(r"^(?:no[, ]+)?(?:that(?:'s| was| is) (?:wrong|not right|not what i (?:said|asked|meant|wanted))|wrong answer|you got that wrong)[.!]?$", re.I)
_collector = contextvars.ContextVar("echo_say_collector", default=None)


class Collector:
    """Replies said while actions run. Closed at the end of the turn, so a task still running later speaks normally."""

    def __init__(self):
        self.open, self.said = True, []


def collecting(speech):
    """Called by the listener's say(): True = kept for the end of the turn, do not speak now."""
    c = _collector.get()
    if c is None or not c.open:
        return False
    if speech:
        c.said.append(speech)
    return True


# ------------------------------------------------------------------ the text log (this computer only, 90 days)
def log_heard(row, path=None, now=None):
    path, now = path or HEARD, now or time.time()
    if not path:                 # ECHO_HEARD_LOG="" keeps no log
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps({"t": round(now, 1), **row}, ensure_ascii=False) + "\n")
        prune(path, now)
    except OSError:
        pass


def prune(path, now, every=86400, _last={}):
    """Drops rows older than KEEP_DAYS, at most once a day per process."""
    if now - _last.get(path, 0) < every:
        return
    _last[path] = now
    keep, dropped = [], 0
    with open(path) as f:
        for line in f:
            try:
                old = json.loads(line)["t"] < now - KEEP_DAYS * 86400
            except (ValueError, KeyError, TypeError):
                old = True
            dropped += old
            if not old:
                keep.append(line)
    if dropped:
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.writelines(keep)
        os.replace(tmp, path)


# ------------------------------------------------------------------ what is going on
async def facts(lis, se=None, duck=None):
    out = []
    try:
        now = lis.timers.clock() if lis.timers is not None else time.time()
        if lis.timers is not None:
            run = [f"{t['name']} {max(1, round((t['end'] - now) / 60))} minutes left" if t["end"] - now >= 60 else f"{t['name']} {max(0, round(t['end'] - now))} seconds left"
                   for t in lis.timers.list_running()[:4]]
            out.append("timers: " + ", ".join(run) if run else "no timers")
            if lis.timers.ringing():
                out.append("a timer is ringing")
        if lis.reminders is not None and lis.reminders.pending():
            out.append("reminders: " + ", ".join(t["name"] for t in lis.reminders.pending()[:5]))
        held = duck is not None and (getattr(duck, "paused", None) is not None or getattr(duck, "api_paused", None) is not None)
        playing = held or (se is not None and await asyncio.wait_for(asyncio.to_thread(se.playing), 0.5))
        out.append("music playing on this speaker" if playing else "no music")
        if lis._tv_is_on():
            out.append("TV on")
        ck = lis.cooking
        if ck is not None and ck.active():
            r = ck.recipe or {}
            out.append("recipe open: " + str(r.get("title") or r.get("dish") or "a recipe") + (f", {len(r['steps'])} steps" if r.get("steps") else ""))
        art = lis.current_art()
        if art:
            out.append("a painting was on the screen")
    except Exception:                 # a missing fact never stops a request
        pass
    return out


# ------------------------------------------------------------------ weather as data
def weather_data(ha):
    st = ha.state(echo_weather.ENTITY)
    if st["state"] in ("unavailable", "unknown"):
        raise ValueError("weather unavailable")

    def fc(kind):
        return ha.service("weather", "get_forecasts", {"entity_id": echo_weather.ENTITY, "type": kind}, response=True)["service_response"][echo_weather.ENTITY]["forecast"]
    tz = dt.datetime.now().astimezone().tzinfo

    def day(s):
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(tz)
    a = st["attributes"]
    rows = [f"Now: {st['state']}, {a.get('temperature')} degrees, humidity {a.get('humidity')} percent, wind {a.get('wind_speed')} {a.get('wind_speed_unit', '')}"]
    for d in fc("daily"):
        chance = d.get("precipitation_probability")
        rows.append(f"{day(d['datetime']):%A %B %d}: {d.get('condition')}, high {d.get('temperature')}, low {d.get('templow')}, rain {d.get('precipitation')} "
                    f"{a.get('precipitation_unit', '')}" + (f", chance {chance} percent" if chance is not None else "") + f", wind {d.get('wind_speed')}")
    rows.append("Hour by hour:")
    for h in fc("hourly")[:36:2]:
        rows.append(f"{day(h['datetime']):%A %I %p}: {h.get('condition')}, {h.get('temperature')} degrees, rain {h.get('precipitation')}, wind {h.get('wind_speed')}")
    return "\n".join(str(r) for r in rows)


# ------------------------------------------------------------------ the actions
class Actions:
    def __init__(self, lis, mod, text, post, log):
        self.lis, self.L, self.text, self.post, self.log = lis, mod, text, post, log
        self.private = False        # calendar words: spoken, never kept in the conversation or the log
        self.in_ctx = False         # Claude's own path already added this turn to the conversation

    async def run(self, c):
        """-> what to say ('' = nothing). The existing code may also say things through the collector."""
        return await getattr(self, "_" + c.name)(c.args)

    async def lanes(self, phrase):
        await self.lis.lanes(phrase)
        return ""

    def ha(self):
        return echo_lists.HAClient(self.L.HA_API, self.L.ha_token, timeout=8)

    async def _answer(self, a):
        if echo_local_tier.mathy(self.text):            # arithmetic: let the model work it out first
            tier = self.lis.local_tier()
            if tier is not None:
                try:
                    r = await asyncio.to_thread(tier.local, [{"role": "system", "content": B.WORD_SYSTEM.split(" from the data")[0] + "."},
                                                             *tier.ctx.messages(), {"role": "user", "content": self.text}], True)
                    s = echo_local_tier.clean_for_speech(r.get("text") or "")
                    if s and not B.claims(s):
                        return s
                except Exception as e:
                    self.log(f"brain: sum not worked out ({type(e).__name__}); using the first answer")
        return echo_local_tier.clean_for_speech(a["text"], max_sentences=3, max_chars=380)

    async def _weather(self, a):
        try:
            data = await asyncio.to_thread(weather_data, self.ha())
        except Exception as e:
            self.log(f"brain: weather data failed ({type(e).__name__})")
            return "I can't get the weather right now."
        try:
            s = await asyncio.to_thread(B.word, self.post, a["question"], data)
        except Exception as e:
            self.log(f"brain: weather wording failed ({type(e).__name__})")
            s = ""
        return s or await asyncio.to_thread(echo_weather.handle, echo_weather.parse(self.text) or
                                            {"topic": "general", "day": None, "part": None, "weekend": False, "now": False, "when": False}, self.ha())

    async def _timer(self, a):
        if self.lis.timers is None:
            return "Timers are off."
        act = a["action"]
        if act == "stop_ringing":
            self.lis.timers.ack(release=False)
            if self.lis.reminders is not None:
                self.lis.reminders.ack(release=False)
            return ""
        return self.lis.timers.handle("timer." + act, {"seconds": a.get("seconds"), "name": a.get("name")})

    async def _reminder(self, a):
        rem = self.lis.reminders
        if rem is None:
            return "Reminders are off."
        act = a["action"]
        if act == "set":
            t = re.sub(r"^(?:to|that) ", "", a["text"], flags=re.I)
            w = a.get("when", "")
            if w and not re.match(r"(?:at|in|on|tomorrow|today|tonight|this|next|every)\b", w, re.I):
                w = "at " + w
            return rem.handle("reminder.set", {"text": f"remind me to {t} {w}".strip()})
        return rem.handle("reminder." + act, {"name": a.get("text")})

    async def _calendar(self, a):
        ag = getattr(self.lis, "agenda", None)
        if ag is None:
            return "The calendar is off."
        self.private = True
        act = a["action"]
        ok = await self.lis.agenda_intent("agenda." + ("when" if act == "find" else act),
                                          {"title": a["title"]} if act == "find" else {"day": a.get("day", "today")}, self.text)
        return "" if ok else f"I don't see {a.get('title', 'that')} on the calendar."

    async def _shopping_list(self, a):
        if self.lis.lists is None:
            return "The shopping list is off."
        return await asyncio.to_thread(self.lis.lists.handle, {"read": "list.show"}.get(a["action"], "list." + a["action"]), {"items": a.get("items", [])}) or ""

    async def _music(self, a):
        act = a["action"]
        if act == "sleep":
            return self.lis.timers.handle("spotify.sleep_timer", {"seconds": a["seconds"]}) if self.lis.timers is not None else "Timers are off."
        self.lis.lat["route"] = "music"
        cmd = {"play": "play:" + a.get("query", ""), "now_playing": "now"}.get(act, act)
        await self.lis.music("play " + a["query"] if act == "play" else self.text, cmd)
        return ""

    async def _volume(self, a):
        await self.lis.music_volume("volume." + a["action"], {"level": a["level"]} if "level" in a else {})
        return ""

    async def _tv(self, a):
        if getattr(self.lis, "tv", None) is None:
            return "TV control is off."
        act, app = a["action"], B.APPS.get(a.get("app", ""))
        tgt = [echo_tv.ONN if a.get("box") == "google tv box" and not echo_tv.ONE else echo_tv.TCL]
        keys = {"pause": "MEDIA_PLAY_PAUSE", "play_pause": "MEDIA_PLAY_PAUSE", "volume_up": "VOLUME_UP", "volume_down": "VOLUME_DOWN",
                "mute": "MUTE", "home": "HOME", "back": "BACK", "ok": "DPAD_CENTER"}
        if act in keys:
            intent, args = "tv.key", {"targets": tgt, "key": keys[act]}
        elif act in ("power_on", "power_off"):
            intent, args = "tv." + act, {"targets": tgt}
        elif act == "open":
            intent, args = ("tv.youtube", {"targets": tgt}) if app == "yttv" else ("tv.open", {"targets": tgt, "app": app})
        else:
            if app is None:
                return f"Which app is {a['title']} on?"
            intent, args = "tv.search", {"targets": tgt, "app": app, "query": a["title"], "play": True}
        await self.lis.tv_intent(intent, args, self.text)
        return ""

    async def _cooking(self, a):
        ck = self.lis.cooking
        if ck is None:
            return "Cooking mode is off."
        act = a["action"]
        ctx = self.lis.timers.ctx() if self.lis.timers is not None else None
        hit = None if act in ("start", "question") else ck.match({"next": "next", "back": "back", "repeat": "repeat", "ingredients": "ingredients", "stop": "stop cooking"}[act], ctx=ctx)
        if act == "start":
            hit = ("cook.start", {"dish": a["text"], "servings": None})
        elif act == "question":
            if not ck.active():
                return await self._answer({"text": "I have no recipe open right now."})
            hit = ck.match(self.text, ctx=ctx) or ("cook.ask", {"question": a["text"]})
        if hit is None:
            return "There is no recipe open. Say, let's make, and the dish."
        self.lis.lat["route"] = "cook:" + hit[0]
        reply = await ck.handle(hit[0], hit[1], self.text)
        if reply:
            self.lis.after_question(self.lis.lat["route"], reply)
        return reply or ""

    async def _home(self, a):
        cmd = a["command"].strip()
        si, sa = echo_lists.match_scene(cmd)
        if si and self.lis.lists is not None:
            return await asyncio.to_thread(self.lis.lists.scene, sa["scene"])
        temp = re.search(r"\b(\d{2,3})(?: degrees)?\b", cmd)
        if temp and re.search(r"thermostat|temperature|floor|upstairs|downstairs|heat|degrees", cmd, re.I) and not 60 <= int(temp.group(1)) <= 80:
            return "I only set the thermostat between 60 and 80."
        rtype, code, speech = await asyncio.to_thread(self.lis.ha.ask, cmd)
        self.log(f"brain: home assistant: {rtype}{'/' + code if code else ''}")
        if rtype == "error":
            return speech or "Home Assistant could not do that."
        return speech or "Done."

    async def _note(self, a):
        act, t = a["action"], a.get("text", "")
        open_mic = bool(self.lis.lat.get("followup"))
        if act in ("add", "clear") and not echo_notes.asked(act, self.text, open_mic):
            self.log(f"brain: note {act} was not asked for; nothing done")      # overheard talk, or the model's own idea
            if open_mic:
                return ""
            return ("I did not save anything. For a note, say leave a note, and then the message." if act == "add"
                    else "I left the notes alone. Tap Done on a note to take it down, or say clear the notes.")
        if act in ("read", "find"):
            self.private = "(read the sticky notes aloud)"      # spoken only: old notes never become part of a model's conversation
        return await asyncio.to_thread(echo_notes.handle, act, {"text": t[:1].upper() + t[1:], "one": act == "clear" and not echo_notes.says_all(self.text)})

    async def _message(self, a):
        return await self.lis.message_intent("record", {"to": a.get("to", ""), "body": ""}) or ""

    async def _listen_for(self, a):
        if self.lis.ears is None:
            return "Listening for sounds is off."
        p = a["phrase"]
        i, args = echo_ears.match(p)
        if not i:
            i, args = echo_ears.match("tell me when " + re.sub(r"^(?:tell me |let me know )?(?:when |if )?", "", p, flags=re.I))
        return await asyncio.to_thread(self.lis.ears.handle, i, args) if i else "I can't listen for that."

    async def _news(self, a):
        t = a.get("topic")
        if not t:
            return await self.lis.news_brief()
        return await self.lis.lookup_reply(t, echo_lookup.wants_news(self.text), echo_lookup.wants_media(self.text))

    async def _show(self, a):
        if a["page"] == "calendar":
            return await self._calendar({"action": "show"})
        self.lis.lat["route"] = a["page"]
        await self.lis.go_page(self.L.HOME_URL if a["page"] == "home" else self.L.CLAUDE_URL, a["page"])
        return ""

    async def _feature(self, a):
        if a["phrase"].startswith("stop listening for"):
            fu = self.lis.followup()
            return (fu.voice_toggle(a["phrase"]) if fu is not None else None) or "It is already off."
        return await self.lanes(a["phrase"])

    async def _clock(self, a):
        now = dt.datetime.now().astimezone()
        place = a.get("place", "")
        there = now
        if place or a.get("timezone"):
            try:
                there = now.astimezone(zoneinfo.ZoneInfo(a.get("timezone", "")))
            except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
                return f"I don't know the time zone for {place or 'that'}."
        t = f"{there:%I:%M %p}".lstrip("0")
        day = f"{there:%A, %B} {there.day}"
        where = f" in {place}" if place else ""
        if re.search(r"\b(?:day|date)\b", self.text, re.I):
            return f"It is {day}{where}."
        return f"It is {t}{where}" + (f", {there:%A}." if there.date() != now.date() else ".")

    async def _web_search(self, a):
        """The local SearXNG server asks public search engines; only the search words leave this computer."""
        self.lis.vs.set("thinking", text=self.text, hint="Searching the web")
        res = await asyncio.to_thread(echo_lookup.search, a["query"], None, urllib.request.urlopen, False)
        if not res:
            return "I could not find that on the web."
        rows = "\n".join(f"- {r['title']}. {r['text']} ({r['source']}{', ' + r['date'] if r['date'] else ''})" for r in res)
        try:
            return await asyncio.to_thread(B.word, self.post, a["question"], rows, None, B.WEB_SYSTEM) or "I could not find that on the web."
        except Exception as e:
            self.log(f"brain: web wording failed ({type(e).__name__})")
            return echo_lookup.read_titles(a["query"], res)

    async def _ask_claude(self, a):
        self.lis.vs.set("thinking", text=self.text, hint="Asking Claude")
        r = await self.lis.local_answer(a["question"], "claude")
        if r is None or r.tier == "error":
            return CLAUDE_FAIL
        self.in_ctx = True
        return r.speech


# ------------------------------------------------------------------ one request
async def turn(lis, text, mod, log=print, post=None):
    if not B.ENABLED:
        return False
    t0 = time.monotonic()
    said = re.sub(r"^(?:(?:hey|ok|okay)[, ]+)?jarvis\b[,.!?]*\s*", "", text.strip(), flags=re.I)
    if not re.search(r"[A-Za-z0-9]", said):
        return False
    tier = lis.local_tier()
    if tier is None:
        return False
    if echo_notes.vault_request(said):      # no model sees it, and nothing here can open the vault
        lis.lat["route"] = "vault:refused"
        await lis.say(echo_notes.VAULT_REPLY)
        return True
    if WRONG.match(said):
        log_heard({"text": text, "mark": "wrong"})
        lis.lat["route"] = "brain:wrong"
        await lis.say("Okay, I marked that as wrong.")
        return True
    if echo_local_tier.RESPECT_LEASE and tier.lease():
        log("brain: the model is reserved; using the old lanes")
        return False
    if post is None:
        w = warmer(lis, log)
        post = B.poster(w.lm, await asyncio.to_thread(time_limit, w))
    lis.vs.set("thinking", text=text, hint="Thinking")
    # The open-microphone rules always, also right after the wake word: the wake word is sometimes heard by mistake, or by people who then talk to
    # each other. 160 held-back lines: talk ignored 66 of 80 (told B.NAMED: 37), real requests 80 of 80 (79).
    # A tap on Talk is meant for it.
    fs = [B.NAMED if lis.lat.get("tap") else B.OPEN_MIC]
    fs += await facts(lis, mod.spotify_echo if mod.ECHO_MUSIC else None, mod.media_duck.default())
    try:
        calls = await asyncio.to_thread(B.decide, post, said, tier.ctx.messages(), None, fs, said != text.strip())
    except Exception as e:      # B.Bad, a timeout, the model down: the old lanes take it
        log(f"brain: no decision after {(time.monotonic() - t0) * 1000:.0f} ms ({type(e).__name__}); using the old lanes")
        log_heard({"text": text, "calls": None, "why": type(e).__name__})
        return False
    warmer(lis, log).used()
    ms = (time.monotonic() - t0) * 1000
    lis.lat["brain_ms"] = ms
    names = "+".join(c.name + (":" + c.args["action"] if "action" in c.args else "") for c in calls)
    log(f"brain: {names} in {ms:.0f} ms")
    if calls[0].name == "ignore":
        unsure = calls[0].args.get("instead_of")
        log("not addressed to me (brain" + (f"; it leaned to {unsure}" if unsure else "") + "): staying silent")
        lis.lat["route"] = "brain:ignored"
        log_heard({"text": text, "calls": ["ignore"], "ms": round(ms), **({"instead_of": unsure} if unsure else {})})
        lis.vs.set("idle")
        return True
    acts = Actions(lis, mod, said, post, log)
    col = Collector()
    col.open = not (len(calls) == 1 and calls[0].name == "feature")     # one old feature alone (messages, videos) speaks for itself, in its own order
    token = _collector.set(col)
    parts, failed = [], None
    route = None
    try:
        for c in calls:
            lis.lat["route"] = "brain:" + c.name
            try:
                r = await acts.run(c)
            except Exception as e:
                failed = c.name
                log(f"brain: {c.name} failed: {type(e).__name__}: {e}")
                lis.vs.set("error", text=text, hint="Something went wrong")
                r = "Sorry, that did not work."
            route = lis.lat.get("route")
            parts += [s for s in (*col.said, r) if s]
            col.said.clear()
    finally:
        col.open = False
        _collector.reset(token)
    speech = " ".join(p if p[-1:] in ".!?" else p + "." for p in dict.fromkeys(parts))
    keep = (acts.private if isinstance(acts.private, str) else "(read the calendar aloud)") if acts.private else speech
    if not acts.in_ctx:
        tier.ctx.add(said, keep or "(done)", "local")
    log_heard({"text": text, "calls": [{"name": c.name, **c.args} for c in calls], "said": keep, "ms": round(ms), **({"failed": failed} if failed else {})})
    # follow-up rules read the route: music, TV and page changes keep their old names, everything else is the brain's
    if any(c.name == "tv" for c in calls):
        lis.lat["route"] = "tv:brain"
    elif any(c.name == "music" and c.args["action"] != "sleep" for c in calls):
        lis.lat["route"] = "music"
    else:
        lis.lat["route"] = route
    if calls[-1].name in ("answer", "ask_claude", "web_search", "weather", "news"):
        lis.lat["answer"] = "local"
    if speech:
        await lis.say(speech, cache=False)
        if lis.lat["route"] == "music":
            lis.after_question("music", speech)
    elif lis.vs.state == "thinking" and not failed:
        lis.vs.set("thinking", text=text, hint="Done")
    return True


def busy(lm, timeout=0.3):
    """True when the local server is working on another request (llama.cpp's /slots). An error counts as not busy."""
    try:
        port, _ = lm.pick()
        c = http.client.HTTPConnection(lm.host, port, timeout=timeout)
        c.request("GET", "/slots")
        d = json.loads(c.getresponse().read())
        c.close()
        return bool(d) and all(s.get("is_processing") for s in d)
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def brain_model(lis):
    if getattr(lis, "_brain_lm", None) is None:
        lis._brain_lm = echo_local_tier.LocalModel()
    return lis._brain_lm


def warmer(lis, log=print):
    if getattr(lis, "_brain_warmer", None) is None:
        lis._brain_warmer = Warmer(brain_model(lis), log)
    return lis._brain_warmer


def time_limit(w):
    """How long a decision may take. Short while the server works for somebody else; our own warm-up is no such work: the request needs it."""
    return BUSY_TIMEOUT_S if not w.running and busy(w.lm) else B.TIMEOUT_S


class Warmer:
    """Keeps the instructions (about 3,000 tokens) in the model server's cache, so a request does not wait while they are read (2.4 s measured on a
    graphics card after a restart, 0.3 s with them in the cache). They are read again when the server comes back after a restart, when a reservation
    ends, and at the wake word after a quiet time, because another program may have pushed them out. The calls block: use a daemon thread."""

    def __init__(self, lm, log=print, clock=time.monotonic, leased=None):
        self.lm, self.log, self.clock = lm, log, clock
        self.leased = leased or (lambda: echo_local_tier.RESPECT_LEASE and echo_local_tier.lease_held())
        self.port = None            # the port whose server has read the instructions
        self.failed = False         # the last try failed and was logged: a server that keeps refusing is not logged every time
        self.last = 0.0             # when they were last used there
        self._one = threading.Lock()

    @property
    def running(self):
        return self._one.locked()

    def used(self):
        """A real request was answered: the instructions are in the cache now."""
        self.port, self.last = self.lm.port, self.clock()

    def warm(self):
        """One request for one token -> True when the model has read the instructions. Left out while the model is reserved or busy."""
        if not self._one.acquire(blocking=False):
            return False
        try:
            if self.leased() or busy(self.lm):
                return False
            t0 = time.monotonic()
            B.poster(self.lm, WARM_TIMEOUT_S)(dict(messages=B.messages("Hello."), tools=B.TOOLS, tool_choice="required", temperature=0, max_tokens=1,
                                                   chat_template_kwargs={"enable_thinking": False}))
            self.used()
            self.failed = False
            self.log(f"brain: instructions ready in the model's cache ({(time.monotonic() - t0) * 1000:.0f} ms)")
            return True
        except (OSError, ValueError, http.client.HTTPException) as e:
            self.port = None
            if not self.failed:
                self.log(f"brain: the model did not take its instructions ({type(e).__name__})")
            self.failed = True
            return False
        finally:
            self._one.release()

    def check(self):
        """One look at the server: read the instructions if it was away, reserved or replaced since the last look."""
        if self.running:
            return
        port, _ = self.lm.pick()
        if self.leased() or not self.lm.probe(port):
            self.port = None
        elif self.port != port:
            self.warm()

    def wake(self):
        """At the wake word: the time while the person speaks is enough to read the instructions. Not after a recent request: that would push the
        conversation so far out of the cache."""
        if self.port is None or self.clock() - self.last > WARM_FRESH_S:
            self.warm()

    async def run(self, blocking, every=None):
        """`blocking`: how the calls run, the listener's in_daemon_thread, so that a slow model never holds up a stop."""
        while True:
            try:
                await blocking(self.check)
            except Exception as e:
                self.log(f"brain: warm-up check failed ({type(e).__name__})")
            await asyncio.sleep(WARM_CHECK_S if every is None else every)
