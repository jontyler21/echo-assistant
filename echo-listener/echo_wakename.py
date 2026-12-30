"""The name the assistant answers to: "Nocti" (new installations), only "Okay Nocti", those two together, or "Hey Jarvis".

ECHO_WAKE_NAMES lists the wake word models to listen for, separated by commas; setup writes it from [assistant] wake_word. Without it the name is
"Hey Jarvis", which was the only one before there was a choice. Each is the name of a model
file, see wake-training/. "nocti" was trained with many openings in front of the name ("hey", "okay", "listen", "good morning") and with none.

Some thirty places know how the speech model writes "Jarvis" and leave it out of a command. So that they all know "Nocti" too, a transcript has "Nocti"
changed to "Jarvis" as soon as it arrives (heard()), and changed back where a person or a language model reads it (shown()). With "Hey Jarvis" none of
this does anything.

"Nocti" is not a word, so the speech model writes many things for it. SPELLINGS are not words either and count everywhere. Real words count only in the
second or two of sound around a wake (at_wake()), where the wake word model has already heard the phrase: behind "okay" most words with an N
("okay, naughty", "okay, not tea"), and otherwise "naughty", "not" with another word, and a few more, as the first thing said or behind another opening
("listen, naughty"). "That was naughty" or
"two weeks notice" on the television do not pass. wake-training/README.md says how this was found.

Standard library only (the listener runs under python3 -I).
"""
import os
import re

JARVIS, NOCTI = ("hey_jarvis",), ("okay_nocti", "nocti")
# Not words: nocti, nocty, noctie, noctier, nakti, nakty, nopti, napti, nafty, nogti and so on; "nocturnal" is one, and stays. Then a few without the K.
SPELLINGS = r"noct(?!u)[a-z]{0,3}|n[aou](?:c|k|ck|g|p|f|v)t(?:i|y|ie|e)|nati|makti"
FIRST_WORDS = r"(?:no|not|now|nop|nok|knock)\W+(?!no\b|not\b)[a-z]+|naughty|natty|nazi|knocked(?: it)?"      # "not tea", "not the": one word written as two
# "Okay, now ..." is ordinary talk, but also what "Okay Nocti" is often written as. Leaving it out let no fewer false wakes through, and lost 8 of 100 real ones.

# What people say in front of the name. CALLS only call it, so they go with the name: "Listen, Nocti, pause" is "pause". GREETINGS mean something of their own.
CALLS = r"hey there|hey|hi there|hi|o\.?\s?k\b\.?|okay|hello|hullo|yo|listen(?: up)?|al(?:l ?)?right|excuse me|wake up|oh"
GREETINGS = r"good (?:morning|afternoon|evening|night)|thanks|thank you|please"
HEARD_AS = r"high|hay|excuse"                       # "hi" and the like, as the speech model writes them before a name it does not know

_LEAD = rf"\b(?:{CALLS})[\s,.!?]+"
_NAME = re.compile(rf"(?P<lead>{_LEAD})?\b(?:{SPELLINGS})\b", re.I)
_OKAY = re.compile(rf"\bo(?:\.?\s?k\b\.?|kay)[\s,.!]+(?:{FIRST_WORDS}|k?n[a-z]+)\b|\b(?:o\s?)?[ao]?[kg][aei]?n[aou][a-z]{{0,2}}t(?:i|y|ie)\b", re.I)
# "Oh, not ..." and "oh no" are too common to count.
_OPENED = re.compile(rf"^\W*(?:(?:{CALLS.removesuffix('|oh')}|{HEARD_AS})|(?P<greeting>{GREETINGS}))[\s,.!?]+(?:{FIRST_WORDS}|knocking|notty|na[a-z]{{0,2}}[dgkt]i|nogdi)\b"
                     rf"|\b(?:h[ae]?i?|yo|o|i)n[aou](?:c|ch|ck|k)t(?:i|y|ie)\b", re.I)          # "Hainocti", "Yonakti": written as one word
_FIRST = re.compile(rf"^\W*(?:{FIRST_WORDS})\b", re.I)


def parse(value) -> tuple:
    """The value of ECHO_WAKE_NAMES -> names of models, each once."""
    names = tuple(dict.fromkeys(n for n in re.split(r"[\s,]+", value or "") if n)) or JARVIS
    if names != JARVIS and not set(names) <= set(NOCTI):
        raise ValueError(f"ECHO_WAKE_NAMES is {value!r}; it can be hey_jarvis, okay_nocti, nocti, or okay_nocti,nocti")
    return names


class WakeName:
    def __init__(self, models: tuple):
        self.models = models
        self.is_jarvis = models == JARVIS
        self.name = "Jarvis" if self.is_jarvis else "Nocti"
        self.phrase = "Hey Jarvis" if self.is_jarvis else "Nocti" if "nocti" in models else "Okay Nocti"       # "nocti" takes any opening, or none

    def heard(self, text):
        """A transcript as the rules of the package expect it: "Okay Nocti, pause" -> "Hey Jarvis, pause"."""
        if self.is_jarvis or not text:
            return text
        return _NAME.sub(lambda m: "Hey Jarvis" if m["lead"] else "Jarvis", text)

    def at_wake(self, text):
        """The same for the sound around a wake, where words that only sound like the name count too."""
        if self.is_jarvis or not text:
            return text
        text = self.heard(text)
        if "Jarvis" in text:
            return text
        text = _OKAY.sub("Hey Jarvis", text, count=1)
        if "nocti" in self.models and "Jarvis" not in text:
            text = _OPENED.sub(lambda m: f"{m['greeting']} Jarvis" if m["greeting"] else "Hey Jarvis", text, count=1)
        if "nocti" in self.models and "Jarvis" not in text:
            text = _FIRST.sub("Jarvis", text)
        return text

    def shown(self, text):
        """The way back, for the screen and for a language model."""
        if self.is_jarvis or not text:
            return text
        return re.sub(r"\bJarvis\b", self.name, re.sub(r"\bHey Jarvis\b", self.phrase, text))

    def call(self, prompt: str) -> str:
        """A prompt written for Jarvis, with the name in use."""
        return prompt.replace("Jarvis", self.name)


NAME = WakeName(parse(os.environ.get("ECHO_WAKE_NAMES")))
