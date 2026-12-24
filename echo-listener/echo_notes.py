"""Sticky notes for the household: "leave a note ..." puts a card on the Echo dashboard until it is tapped.

The notes live in one JSON file with a fixed path (never taken from what was said or from a model), outside the vault.
This is the only thing the Echo may save and read back: there is no path, folder or vault argument anywhere here.
The listener (this module) adds, reads, searches and clears; the bridge reads the file for the dashboard and removes a note
when it is tapped. Both take the same lock file and replace the file atomically. ECHO_NOTES=off turns the voice commands off.
"""
import contextlib
import fcntl
import json
import os
import re
import stat
import time
import unicodedata

PATH = os.environ.get("ECHO_NOTES_FILE", os.path.expanduser("~/.local/state/echo-notes.json"))
MAX_NOTES = 4          # what fits on the 5.5" screen
MAX_CHARS = 140
MAX_BYTES = 64 * 1024  # a notes file bigger than this is damaged, not read

_P = r"^(?:(?:(?:hey |ok |okay )?jarvis|please|can you|could you|would you|will you|just|go ahead and|and|also|i want you to|i need you to|i(?:'d| would) like you to)[,.]? )*"
_NOTE = r"(?:sticky[- ]?|post[- ]?it )?note"
_MAKE = r"(?:leave|make|take|add|post|write|save|put(?: up)?|stick(?: up)?|create)"
_A = r"(?:an? |another |one more )(?:new |quick |little |short )?"
_NAME = r"(?!(?:me|us|sure|down|my|our|your|the|a|an|that|this|it|myself|him|her|them|some|more|one|everyone)\b)"      # words that are not somebody's name
# "a note", "us a note", "Alice a note" (one name, and only with "a": "make sure to note that ..." is not a request for one)
_ASKED = _MAKE + r" (?:(?P<to>" + _NAME + r"[a-z][a-z'-]*) " + _A + r"|(?:(?:me|us) )?(?:" + _A + r")?)" + _NOTE + r"\b(?!s)"
_ADD = re.compile(_P + _ASKED + r"(?: (?:up )?on the (?:board|screen|fridge|dashboard|wall|echo))?(?: for (?P<to2>" + _NAME + r"[a-z][a-z'-]*))?"
                  r"(?:[,:.]? (?:that says|that|saying|to say))?(?P<body>.*)$", re.I)
_READ = re.compile(_P + r"(?:read(?: me)?(?: out)?(?: the| my| our)?(?: last| latest| recent)? " + _NOTE + r"s?"
                   r"|(?:are there |do (?:i|we) have )?any " + _NOTE + r"s"
                   r"|what(?:'s| is| are|'re) (?:on )?(?:the |my |our )?" + _NOTE + r"s?(?: say)?)[.?!]*$", re.I)
_CLEARING = r"(?:clear|delete|remove|erase)(?: all)?(?: of)?(?: the| my| our)? " + _NOTE + r"s?\b"
_CLEAR = re.compile(_P + _CLEARING + r"[.?!]*$", re.I)
_FIND = re.compile(_P + r"(?:what did (?:i|we) (?:note|jot|write)(?: down)? (?:about|on)"
                   r"|(?:is there|do (?:i|we) have) (?:a|any) " + _NOTE + r"s? (?:about|on)"
                   r"|what (?:do|does) (?:the |my |our )?" + _NOTE + r"s? say about"
                   r"|(?:search|check|look (?:in|through)|find in) (?:the |my |our )?" + _NOTE + r"s (?:for|about))\s+(.+?)[.?!]*$", re.I)
# The vault is not for the Echo. Asking for it gets one fixed answer and reaches no model. This wording is only a courtesy: nothing in the
# listener can open the vault, so a request it misses still finds nothing.
_VAULT = re.compile(r"\b(?:my|our) vault\b|\bobsidian\b|\bvault notes?\b|\bvoice captures?\b|\b(?:search|check|read|open|look (?:in|into|through|inside)) the vault\b"
                    r"|\bwhat (?:does|do|did) the vault\b|\b(?:add|save|put|send|write|file|log|jot|note)\b.* (?:to|in|into) the vault\b|" + _P[1:] + r"vault[,:.;] ", re.I)
_ELSE = re.compile(_P + r"(?:remind|set (?:a|an) (?:reminder|timer|alarm)|add .+ to (?:the|my|our) (?:shopping |grocery )?list\b)", re.I)
VAULT_REPLY = "I can't use your vault from here. I can keep sticky notes: say, leave a note, and then the message."
ASK_REPLY = "What should the note say?"
ASK_S = 20          # how long that question waits for the words
_CANCEL = re.compile(_P + r"(?:never ?mind|cancel(?: (?:it|that|the note))?|stop|nothing|forget (?:it|that)|no(?: thanks| thank you)?|no note)[.!?]*$", re.I)
# The user's own words must ask for a note before one is saved or all are cleared, whatever a model chose. From the open microphone the
# request has to start the sentence; right after the wake word it may also follow "and" or "then" (two requests in one sentence).
_AFTER = r"(?:\b(?:and|then|also)\b|[,.;])\s+(?:then |also |please |can you |could you )*"
_WANTS = {"add": re.compile(_ASKED.replace("(?P<to>", "(?:"), re.I), "clear": re.compile(_CLEARING + r"(?=[.?!,;]*(?:$|\s+(?:and|then|also)\b))", re.I)}      # "delete the note about milk" is not "clear the notes"
_STOP = frozenset("the a an of to and or in on for about my me i we is was it that this what did do have had with at by from note notes "
                  "sticky say says anything something".split())


def enabled():
    return os.environ.get("ECHO_NOTES", "on").lower() not in ("off", "0", "false", "no")


def vault_request(text):
    """True when the words ask for the vault itself. Notes, reminders and lists that only mention one are left alone."""
    t = " ".join((text or "").split())
    return bool(_VAULT.search(t)) and not asked("add", t, open_mic=True) and not _ELSE.match(t)


def asked(what, text, open_mic=False):
    """what: "add" or "clear". Did the user's own words ask for it?"""
    t = " ".join((text or "").split())
    rx = _WANTS[what].pattern
    if what == "clear" and re.search(r"\b(?:keep|except|but|not|don't)\b", t, re.I):
        return False
    return bool(re.match(_P + rx, t, re.I)) or (not open_mic and bool(re.search(_AFTER + rx, t, re.I)))


# With the wake word, words that start like a command are one, not the note that was asked for.
_COMMAND = re.compile(_P + r"(?:set|turn|switch|play|pause|resume|stop|skip|next|add|remind|cancel|open|show|start|mute|volume|louder|quieter|read|what|how|when|who|where|is|are|do|does|will|did|"
                      r"tell me|look up|search|find|leave (?:a |[a-z]+ a )?message|give me|go (?:home|back)|dim|make it|put on|watch|good night|movie mode|timer|weather|news|clear|delete|remove)\b", re.I)


def says_all(text):
    """"clear the notes" is all of them; "delete the note" is one, and which one is not said."""
    return bool(re.search(r"\bnotes\b", text or "", re.I))


def looks_like_command(text):
    return bool(_COMMAND.match(" ".join((text or "").split())))


def is_cancel(text):
    return bool(_CANCEL.match(" ".join((text or "").split())))


def clean(text):
    """Plain text on one line: control, format and private-use characters go, white space becomes single spaces."""
    t = "".join(" " if c.isspace() else c for c in str(text or "") if c.isspace() or unicodedata.category(c)[0] != "C")
    return " ".join(t.split())


def match(text):
    """(intent, args) or (None, None)."""
    t = " ".join((text or "").split())
    if _READ.match(t):
        return "read", {}
    if _CLEAR.match(t):
        return "clear", ({} if says_all(t) else {"one": True})
    m = _FIND.match(t)
    if m:
        return "find", {"text": m.group(1)}
    m = _ADD.match(t)
    if m:
        body, to = m.group("body").strip(" ,.:;-"), m.group("to") or m.group("to2")
        body = body[:1].upper() + body[1:]
        to = to[:1].upper() + to[1:] if to else ""
        if to and not body:
            return "add", {"text": "", "to": to}
        return "add", {"text": f"For {to}: {body}" if to else body}
    return None, None


def _open(path, flags, mode=0o600):
    """open() that never follows a link and only accepts a regular file."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, mode)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return fd


def _load(path):
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, encoding="utf-8") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("notes file too big")
    notes = json.loads(raw)
    if not isinstance(notes, list) or not all(isinstance(n, dict) and isinstance(n.get("text"), str) for n in notes):
        raise ValueError("notes file damaged")
    return notes


def _update(fn, path):
    """Run fn(notes) under the lock; if it returns a list, save that. Returns the notes before the call."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with os.fdopen(_open(path + ".lock", os.O_WRONLY | os.O_CREAT), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        notes = _load(path)
        new = fn(list(notes))
        if new is not None:
            tmp = path + ".tmp"            # the bridge uses the same name, under the same lock
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)             # a leftover, or a link: removed, never written through
            with os.fdopen(_open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w", encoding="utf-8") as f:
                json.dump(new, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        return notes


def _find(notes, query):
    words = [w for w in re.findall(r"[^\W_]+", query.lower()) if len(w) > 2 and w not in _STOP]
    if not words:
        return None
    stems = [w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words]
    hits = [(sum(s in n["text"].lower() for s in stems), i, n) for i, n in enumerate(notes)]
    hits = [h for h in hits if h[0] and h[0] * 2 >= len(stems)]
    return [n for _k, _i, n in sorted(hits, key=lambda h: (-h[0], -h[1]))]


def _say(notes):
    return " ".join(clean(n["text"])[:MAX_CHARS].rstrip(".!?") + "." for n in notes)


def handle(intent, args, path=None, clock=time.time):
    """The spoken reply."""
    path = path or PATH
    try:
        if intent == "add":
            body = clean(args.get("text", ""))
            if not re.search(r"\w", body):
                return "Say leave a note, and then the message."
            if len(body) > MAX_CHARS:
                return "That is too long for a sticky note, so I did not save it. Try about twenty words."
            full = []

            def add(notes):
                if len(notes) >= MAX_NOTES:
                    full.append(True)
                    return None
                now = clock()
                nid = max([int(now * 1000)] + [n["id"] + 1 for n in notes if isinstance(n.get("id"), int)])   # two in one millisecond stay apart
                return notes + [{"id": nid, "text": body, "ts": now}]
            _update(add, path)
            return "The note board is full, so I did not save that. Tap Done on a note first." if full else f"Saved a note: {body.rstrip('.!?')}."
        if intent == "read":
            notes = _update(lambda n: None, path)
            if not notes:
                return "There are no notes."
            head = "One note. " if len(notes) == 1 else f"{len(notes)} notes. "
            return head + _say(notes)
        if intent == "find":
            got = _find(_update(lambda n: None, path), clean(args.get("text", "")))
            if got is None:
                return "Which note should I look for?"
            return _say(got) if got else "I found no sticky note about that."
        if intent == "clear":
            one = bool(args.get("one"))
            had = _update(lambda n: None if one and len(n) > 1 else [], path)
            if one and len(had) > 1:
                return f"There are {len(had)} notes, so I left them. Tap Done on one, or say clear all the notes."
            return "Notes cleared." if had else "There are no notes."
    except (OSError, ValueError, KeyError, TypeError):
        return "I couldn't get to the notes."
    return "I couldn't get to the notes."


def saved(reply):
    """True when handle("add") really saved the note."""
    return reply.startswith("Saved a note")


def remove_prefix(prefix, path=None, suffix=""):
    """Take down the notes that start with prefix and end with suffix (the voice-message reminders). Quiet on trouble."""
    try:
        _update(lambda notes: [x for x in notes if not (str(x.get("text", "")).startswith(prefix) and str(x.get("text", "")).endswith(suffix))], path or PATH)
    except (OSError, ValueError, TypeError):
        pass
