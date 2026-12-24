"""Household answering machine: "leave a message for Alice", say it after "go ahead", and anyone can say
"play the messages" to hear them in your own voice. Audio is stored on this computer only, in
~/.local/state/echo-messages (folder 700, files 600), and a message is deleted once it has been played.
A note on the dashboard ("Message for Alice ...") shows that one is waiting. ECHO_MESSAGES=off turns it off.
"""
import fcntl
import json
import os
import re
import time
import wave

DIR = os.environ.get("ECHO_MESSAGES_DIR", os.path.expanduser("~/.local/state/echo-messages"))
MAX_MESSAGES = 5
MAX_SECONDS = 45
NOTE_PREFIX = "Message for"
NOTE_SUFFIX = "say \"play the messages\""      # both ends mark our own reminder; a person's note that starts the same way stays
RATE = 16000

_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you )?"
_NAME = r"(?P<to>[a-z][a-z'-]*(?: [a-z][a-z'-]*)?)"
_LEAVE = re.compile(_P + r"(?:leave|record|take|make|send|start|give)(?: (?:me|us))?(?: a| an)?(?: new)?(?: (?:voice|audio|spoken))? "
                    r"(?:message|memo)(?: (?:for|to) " + _NAME + r")?(?P<body>(?:[,:]| (?:saying|that|to say)\b).*)?[.!?]*$", re.I)
_LEAVE2 = re.compile(_P + r"(?:leave|send|give) " + _NAME + r" a (?:voice |audio |spoken )?(?:message|memo)(?P<body>(?:[,:]| (?:saying|that|to say)\b).*)?[.!?]*$", re.I)
_PLAY = re.compile(_P + r"(?:(?:play|read|replay)(?: (?:me|us))?(?: back)?(?: (?:the|my|our|any|all|new))* (?:voice |audio )?messages?"
                   r"|(?:do (?:i|we) have|are there|is there|any)(?: any| a)?(?: new)? (?:voice |audio )?messages?"
                   r"|what(?:'s| is| are) (?:my |the |our )?messages?|(?:check|get) (?:my |the |our )?messages?)(?: for [a-z]+)?[.?!]*$", re.I)
_CLEAR = re.compile(_P + r"(?:clear|delete|erase|remove)(?: all)?(?: of)?(?: the| my| our)? (?:voice |audio )?messages?[.?!]*$", re.I)
_CANCEL = re.compile(r"^(?:(?:ok(?:ay)?|no|yes),? )?(?:never ?mind|cancel(?: that| it)?|forget it|stop|no message|skip it|don'?t)[.!?]*$", re.I)


def enabled():
    return os.environ.get("ECHO_MESSAGES", "on").lower() not in ("off", "0", "false", "no")


def match(text):
    """(intent, args) or (None, None). 'record' gives the person it is for (or '') and, when the whole message came in one
    breath, its words ('body'): those are kept as a note, since this utterance's audio also holds the command."""
    t = " ".join((text or "").split())
    if _CLEAR.match(t):
        return "clear", {}
    if _PLAY.match(t):
        return "play", {}
    for rx in (_LEAVE, _LEAVE2):
        m = rx.match(t)
        if m:
            body = (m.group("body") or "").strip(" ,.:;-")
            body = re.sub(r"^(?:saying|that|to say)\b[ ,:]*", "", body, flags=re.I).strip()
            return "record", {"to": (m.group("to") or "").title(), "body": body[:1].upper() + body[1:]}
    return None, None


def is_cancel(text):
    return bool(_CANCEL.match(" ".join((text or "").split())))


def wav_bytes(pcm):
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


class Box:
    def __init__(self, folder=None, clock=time.time):
        self.dir, self.clock = folder or DIR, clock
        self.index = os.path.join(self.dir, "index.json")

    def _locked(self, fn):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        os.chmod(self.dir, 0o700)
        with open(self.index + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with open(self.index) as f:
                    items = json.load(f)
            except (FileNotFoundError, ValueError):
                items = []
            out = fn(items)
            if out is not None:
                with open(self.index + ".tmp", "w") as f:
                    json.dump(out, f)
                os.replace(self.index + ".tmp", self.index)
            return items

    def list(self):
        return self._locked(lambda items: None)

    def add(self, to, pcm):
        """-> the message, or None when the box is full or the audio is empty."""
        pcm = pcm[:MAX_SECONDS * RATE * 2]
        if len(pcm) < RATE // 2 * 2:      # under half a second is not a message
            return None
        now = self.clock()
        item = {"id": int(now * 1000), "to": to or "everyone", "ts": now, "secs": round(len(pcm) / (RATE * 2), 1)}
        added = []

        def put(items):
            if len(items) >= MAX_MESSAGES:
                return None
            fd = os.open(os.path.join(self.dir, f"{item['id']}.wav"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(wav_bytes(pcm))
            added.append(True)
            return items + [item]
        self._locked(put)
        return item if added else None

    def wav(self, item):
        with open(os.path.join(self.dir, f"{item['id']}.wav"), "rb") as f:
            return f.read()

    def delete(self, item):
        self._locked(lambda items: [i for i in items if i["id"] != item["id"]])
        try:
            os.remove(os.path.join(self.dir, f"{item['id']}.wav"))
        except OSError:
            pass

    def clear(self):
        for item in self.list():
            self.delete(item)


def announce_text(item, wall=time.localtime):
    t = time.strftime("%-I:%M %p", wall(item["ts"]))
    return f"Message for {item['to']}, left at {t}."


def note_text(to):
    return f"{NOTE_PREFIX} {to or 'everyone'}: {NOTE_SUFFIX}"
