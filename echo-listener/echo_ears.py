"""Ears: "tell me when the dryer buzzes", "tell me when the popcorn stops", "learn this sound, it's the dryer".
While at least one watch (or a lesson) is open, the mic audio goes through the same sandboxed YAMNet worker as the bark
alerts (echo_bark_worker.py all) and nothing else: no audio is stored, only the 521 class scores of a taught sound.
A watch is one-shot (it ends when it speaks) and ends by itself after EXPIRE_S. ECHO_EARS=off turns the voice commands off.
"""
import json
import math
import os
import queue
import re
import threading
import time
import zipfile

import echo_bark

MODEL = os.environ.get("ECHO_BARK_MODEL") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", "yamnet", "yamnet.tflite")
SOUNDS = os.environ.get("ECHO_SOUNDS_FILE", os.path.expanduser("~/.local/state/echo-sounds.json"))
BLOCK = echo_bark.BLOCK            # 0.975 s of 16 kHz mono s16le
THRESH = 0.45                      # a class score that counts as "heard"
STRONG = 0.8                       # one block this sure is enough
SPAN_S = 10                        # a beep pattern: two hits within this long
SIMILAR = 0.85                     # a taught sound: cosine of the class scores
EXPIRE_S = 3600
LEARN_BLOCKS = 12                  # seconds of mic audio (not clock time) a lesson listens to
LEARN_MIN = 3                      # usable blocks needed
STOP_MIN_HITS, STOP_QUIET = 3, 5   # "stops": heard at least 3 times, then 5 quiet blocks
LOUD = 1.5                         # a block must be this many times the room's noise floor
MAX_SOUNDS = 20

# keywords in what you said -> (what it is called, class names, mode, spoken alert)
_APPLIANCE = ["Beep, bleep", "Buzzer", "Alarm", "Ding", "Ping", "Chime", "Microwave oven", "Alarm clock"]
CATALOGUE = [
    (r"smoke|fire alarm|carbon monoxide", "the smoke alarm", ["Smoke detector, smoke alarm", "Fire alarm"], "start",
     "I hear the smoke alarm."),
    (r"door ?bell|ding ?dong|someone(?: is|'s)? at the door", "the doorbell", ["Doorbell", "Ding-dong"], "start", "I heard the doorbell."),
    (r"knock", "a knock", ["Knock"], "start", "I heard a knock."),
    (r"popcorn|popping", "the popping", ["Crackle", "Burst, pop", "Sizzle", "Frying (food)"], "stop",
     "The popping has stopped. The popcorn should be done."),
    (r"boil|simmer", "the boiling", ["Boiling"], "start", "It sounds like it is boiling."),
    (r"kettle|teapot|whistl", "the whistle", ["Whistle", "Steam whistle"], "start", "I hear a whistle. The kettle may be ready."),
    (r"phone|ringtone", "the phone", ["Telephone bell ringing", "Ringtone"], "start", "I hear a phone ringing."),
    (r"baby|cries|crying", "the crying", ["Baby cry, infant cry", "Crying, sobbing"], "start", "I hear crying."),
    (r"dryer|washer|washing machine|dishwasher|oven|stove|microwave|timer|beep|buzz|alarm|ding", "a beep", _APPLIANCE, "start",
     "I heard a beep. Your {thing} may be done."),
]
_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you )?"
_TELL = re.compile(_P + r"(?:(?:tell|warn|alert|notify|ping) (?:me|us)|let (?:me|us) know|give (?:me|us) a (?:shout|heads[- ]?up))\s+"
                   r"(?:when|if|once|as soon as|after)\s+(.+?)[.?!]*$", re.I)
_LEARN = [re.compile(_P + p + r"[.?!]*$", re.I) for p in (
    r"(?:learn|memorize|remember|listen to|record|teach you)(?: this| that| the| a| my)? sound(?:\s*[,.:;]?\s*(?:it(?:'s| is)|that(?:'s| is)|this is|"
    r"called|name it|it's called|for|as)?\s*(?:the |my |a )?(.+?))?",
    r"learn (?:the |my )?(.+?) sound")]
_FORGET = re.compile(_P + r"(?:forget|delete|remove|unlearn)(?: the| my)? (.+?) sound[.?!]*$", re.I)
_CANCEL = re.compile(_P + r"(?:stop|cancel|quit)(?: watching| listening| waiting)?(?: for)?(?: the| any| all)? (?:sounds?|sound alerts?|sound watch(?:es)?)"
                     r"(?: alerts?| watch(?:es)?)?[.?!]*$|" + _P + r"cancel (?:the |all )?(?:sound )?watch(?:es)?[.?!]*$", re.I)
_LIST = re.compile(_P + r"(?:what|which) sounds (?:do you|can you) (?:know|recognize|hear|listen for)[.?!]*$", re.I)
_STOPS = re.compile(r"\b(?:stop\w*|finish\w*|done popping|quiet|ends?|over)\b", re.I)
_ARTICLES = re.compile(r"^(?:the|my|a|an|our)\s+", re.I)


def enabled():
    return os.environ.get("ECHO_EARS", "on").lower() not in ("off", "0", "false", "no")


def clean_name(s):
    s = _ARTICLES.sub("", " ".join((s or "").lower().split()).strip(" ,.:;"))
    return re.sub(r"\s+(?:sound|noise|beep|buzzer)$", "", s)[:30]


def match(text):
    """(intent, args) or (None, None). intent: tell | learn | forget | cancel | list."""
    t = " ".join((text or "").split())
    if _CANCEL.match(t):
        return "cancel", {}
    if _LIST.match(t):
        return "list", {}
    m = _FORGET.match(t)
    if m:
        return "forget", {"name": clean_name(m.group(1))}
    for rx in _LEARN:
        m = rx.match(t)
        if m:
            return "learn", {"name": clean_name(m.group(1) if m.lastindex else "")}
    m = _TELL.match(t)
    if m:
        return "tell", {"phrase": m.group(1)}
    return None, None


_labels = []


def labels():
    if not _labels:
        try:
            _labels.extend(zipfile.ZipFile(MODEL).read("yamnet_label_list.txt").decode().split("\n"))
        except (OSError, KeyError, zipfile.BadZipFile):
            pass
    return _labels


def class_ids(names):
    lab = labels()
    return [lab.index(n) for n in names if n in lab]


def cosine(a, b):
    num = sum(x * y for x, y in zip(a, b))
    den = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return num / den if den else 0.0


def rms(block):
    import array
    a = array.array("h")
    a.frombytes(block[:len(block) // 2 * 2])
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


class AllScorer(echo_bark.Scorer):
    """The same sandboxed worker, asked for all 521 class scores."""
    ZERO = None

    def __init__(self, log=lambda m: None):
        super().__init__(cmd=echo_bark.CMD + ["all"], log=log)

    @staticmethod
    def _parse(line):
        return [float(x) for x in json.loads(line)["all"]]


def load_sounds(path=None):
    try:
        with open(path or SOUNDS) as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, dict) and len(v.get("vec", [])) == 521}
    except (OSError, ValueError, AttributeError):
        return {}


def save_sounds(sounds, path=None):
    path = path or SOUNDS
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(sounds, f)
    os.replace(path + ".tmp", path)


class Ears:
    def __init__(self, say, scorer=None, floor=lambda: 60.0, path=None, log=lambda m: None, clock=time.monotonic):
        """say(text): speaks, safe to call from any thread. floor(): the room's noise level (chunk rms)."""
        self.say, self.floor, self.path, self.log, self.clock = say, floor, path, log, clock
        self.score = scorer or AllScorer(log=log)
        self.sounds = load_sounds(path)
        self.watchers, self.learning = [], None
        self.buf = bytearray()
        self.q = queue.Queue(maxsize=4)
        self.thread = None
        self.lock = threading.Lock()      # self.watchers: the voice thread changes it while the audio thread goes through it

    # ---- voice
    def handle(self, intent, args):
        """The spoken reply."""
        if intent == "cancel":
            with self.lock:
                n, self.watchers = len(self.watchers), []
            return "Okay, I stopped listening for sounds." if n else "I was not listening for anything."
        if intent == "list":
            names = sorted(self.sounds)
            return ("I know " + ", ".join(names) + ".") if names else "I have not learned any sounds yet. Say learn this sound, it's the dryer."
        if intent == "forget":
            if self.sounds.pop(args["name"], None) is None:
                return f"I do not know a {args['name']} sound."
            save_sounds(self.sounds, self.path)
            with self.lock:
                self.watchers = [w for w in self.watchers if w.get("taught") != args["name"]]
            return f"Okay, I forgot the {args['name']} sound."
        if intent == "learn":
            if not args["name"]:
                return "Say learn this sound, and what it is. For example: learn this sound, it's the dryer."
            if self.learning:
                return "I am already listening for a sound to learn."
            if len(self.sounds) >= MAX_SOUNDS and args["name"] not in self.sounds:
                return "I know too many sounds. Forget one first."
            self.learning = {"name": args["name"], "vecs": [], "n": 0}
            return f"Okay. Make the {args['name']} sound now. I am listening for {LEARN_BLOCKS} seconds."
        if intent == "tell":
            return self._watch(args["phrase"])
        return None

    def _add(self, watch):
        with self.lock:
            self.watchers.append(watch)

    def _watch(self, phrase):
        low = phrase.lower()
        deadline = self.clock() + EXPIRE_S
        for name, s in self.sounds.items():
            if re.search(r"\b" + re.escape(name) + r"s?\b", low):
                self._add({"kind": "taught", "taught": name, "vec": s["vec"], "hits": [], "until": deadline, "say": f"I heard the {name}."})
                return f"Okay. I'll tell you when I hear the {name}."
        for kw, name, names, mode, said in CATALOGUE:
            m = re.search(kw, low)
            if m:
                ids = class_ids(names)
                if not ids:
                    return "I cannot listen for sounds right now."
                if name == "the popping" and not _STOPS.search(low):
                    mode, said = "start", "I hear popping."
                elif name == "a beep":
                    thing = re.search(r"dryer|washer|washing machine|dishwasher|oven|stove|microwave|timer", low)
                    said = said.format(thing=thing.group(0)) if thing else "I heard a beep."
                    name = f"a beep from the {thing.group(0)}" if thing else name
                self._add({"kind": "classes", "ids": ids, "mode": mode, "hits": [], "seen": 0, "last": 0.0, "until": deadline, "say": said})
                return f"Okay. I'll tell you when {name} stops." if mode == "stop" else f"Okay. I'll tell you when I hear {name}."
        if re.search(r"\b(?:hear|sounds?|buzz\w*|beep\w*|rings?|ringing|whistl\w*|alarm|bell|knock\w*|pop\w*|boil\w*|goes off|go off)\b", low):
            return "I do not know that sound yet. Say learn this sound, then what it is, and make the sound."
        return None      # "tell me if it will rain": not about a sound, so the listener goes on with its other routes

    # ---- audio
    def active(self):
        return bool(self.watchers or self.learning)

    def feed(self, chunk):
        """Mic audio from the listener's pump: returns at once, scores nothing unless a watch or lesson is open."""
        if not self.active():
            return
        self.buf += chunk
        while len(self.buf) >= BLOCK:
            block = bytes(self.buf[:BLOCK])
            del self.buf[:BLOCK]
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="ears", daemon=True)
                self.thread.start()
            try:
                self.q.put_nowait(block)
            except queue.Full:
                pass

    def _run(self):
        while True:
            try:
                block = self.q.get(timeout=60)
            except queue.Empty:
                if not self.active():
                    self.score.close()        # nothing to listen for: stop the worker process
                continue
            try:
                self.process(block)
            except Exception as e:
                self.log(f"ears: {type(e).__name__}: {e}")

    def process(self, block):
        if not self.active():
            return
        vec = self.score(block)
        if vec is None:
            return
        now, level, floor = self.clock(), rms(block), max(self.floor(), 1.0)
        if self.learning:
            self._learn(vec, level, floor)
        with self.lock:
            keep = []
            for w in self.watchers:
                if now > w["until"]:
                    self.log("ears: a watch ran out")
                    continue
                if self._fires(w, vec, level, floor, now):
                    self.log(f"ears: heard it ({w['kind']})")
                    self.say(w["say"])
                else:
                    keep.append(w)
            self.watchers = keep

    def _fires(self, w, vec, level, floor, now):
        loud = level >= LOUD * floor
        if w["kind"] == "taught":
            sim = cosine(vec, w["vec"])
            hit, strong = loud and sim >= SIMILAR, loud and sim >= 0.95
        else:
            s = max(vec[i] for i in w["ids"])
            hit, strong = loud and s >= THRESH, loud and s >= STRONG
        if w.get("mode") == "stop":
            if hit:
                w["seen"] += 1
                w["last"] = now
            elif w["seen"] >= STOP_MIN_HITS and now - w["last"] >= STOP_QUIET:
                return True
            return False
        if hit:
            w["hits"] = [t for t in w["hits"] if now - t <= SPAN_S] + [now]
        return bool(hit and (strong or len(w["hits"]) >= 2))

    def _learn(self, vec, level, floor):
        L = self.learning
        L["n"] += 1
        if level >= max(2.0 * floor, 150.0) and vec[0] < 0.5 and vec[494] < 0.5 and max(vec) >= 0.2:   # loud, not speech, not silence, something recognised
            L["vecs"].append(vec)
        if L["n"] < LEARN_BLOCKS:
            return
        self.learning = None
        name, vecs = L["name"], L["vecs"]
        if len(vecs) < LEARN_MIN:
            self.say("I did not hear a clear sound. Try again, a little closer.")
            return
        mean = [sum(v[i] for v in vecs) / len(vecs) for i in range(521)]
        if sum(cosine(v, mean) for v in vecs) / len(vecs) < 0.8:
            self.say("That sound was not steady enough to learn. Try again with just that sound.")
            return
        self.sounds[name] = {"vec": [round(x, 4) for x in mean], "at": time.time()}
        save_sounds(self.sounds, self.path)
        self.say(f"Got it. I will know the {name}.")
