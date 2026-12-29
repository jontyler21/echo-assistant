"""The name the assistant answers to: "Hey Jarvis" (the default), "Okay Nocti", "Nocti", or the last two together.

ECHO_WAKE_NAMES lists the wake word models to listen for, separated by commas; setup writes it from [assistant] wake_word. Each is the name of a model
file, see wake-training/.

Some thirty places know how the speech model writes "Jarvis" and leave it out of a command. So that they all know "Nocti" too, a transcript has "Nocti"
changed to "Jarvis" as soon as it arrives (heard()), and changed back where a person or a language model reads it (shown()). With "Hey Jarvis" none of
this does anything.

"Nocti" is not a word, so the speech model writes many things for it. SPELLINGS are not words either and count everywhere. Real words count only in the
second or two of sound around a wake (at_wake()), where the wake word model has already heard the phrase: behind "okay" most words with an N
("okay, naughty", "okay, not tea"), and without it "naughty", "not" with another word, and a few more, as the first thing said. "That was naughty" or
"two weeks notice" on the television do not pass. wake-training/README.md says how this was found.

Standard library only (the listener runs under python3 -I).
"""
import os
import re

JARVIS, NOCTI = ("hey_jarvis",), ("okay_nocti", "nocti")
# Not words: nocti, nocty, noctie, noctier, nakti, nakty, nopti, napti, nafty, nogti and so on; "nocturnal" is one, and stays. Then a few without the K.
SPELLINGS = r"noct(?!u)[a-z]{0,3}|n[aou](?:c|k|ck|g|p|f|v)t(?:i|y|ie|e)|nati|makti"
FIRST_WORDS = r"(?:no|not|now|nop|nok|knock)\W+(?!no\b|not\b)[a-z]+|naughty|natty|nazi|knocked"      # "not tea", "not the": one word written as two
# "Okay, now ..." is ordinary talk, but also what "Okay Nocti" is often written as. Leaving it out let no fewer false wakes through, and lost 8 of 100 real ones.

_LEAD = r"\b(?:hey|hi|o\.?\s?k\b\.?|okay)[\s,.!]+"
_NAME = re.compile(rf"(?P<lead>{_LEAD})?\b(?:{SPELLINGS})\b", re.I)
_OKAY = re.compile(rf"\bo(?:\.?\s?k\b\.?|kay)[\s,.!]+(?:{FIRST_WORDS}|k?n[a-z]+)\b|\b(?:o\s?)?[ao]?[kg][aei]?n[aou][a-z]{{0,2}}t(?:i|y|ie)\b", re.I)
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
        self.phrase = "Hey Jarvis" if self.is_jarvis else "Okay Nocti" if "okay_nocti" in models else "Nocti"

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
        if "okay_nocti" in self.models:
            text = _OKAY.sub("Hey Jarvis", text, count=1)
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
