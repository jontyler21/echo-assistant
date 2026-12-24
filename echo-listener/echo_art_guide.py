"""Museum guide for the idle art screen: "what painting is this", "who painted this" (answered from the list at
once), "tell me about this painting" (the AI tells the story while the painting is shown again), and "show me more
by this artist". The art page puts the painting in its page title ("Title | Artist | Year"); the listener reads it
from WallPanel before the wake word sends the screen home. ECHO_ART_GUIDE=off turns the voice commands off.
"""
import json
import os
import random
import re

LIST = os.environ.get("ECHO_ART_LIST") or os.path.join(os.path.expanduser(os.environ.get("ECHO_HA_CONFIG_DIR", "~/homeassistant")), "www", "art", "list.json")
FRESH_S = 1800   # a painting seen on screen this recently is "this painting"

_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you )?"
_THIS = r"(?:this|that|the)"
_NOUN = r"(?:painting|picture|artwork|art|piece|work)"
_WHICH = [re.compile(_P + p + r"[.?!]*$", re.I) for p in (
    r"what(?:'s| is) " + _THIS + " " + _NOUN + r"(?: called)?",
    r"what " + _NOUN + r" is (?:this|that)",
    r"(?:what|which) (?:artist|painter) (?:is (?:this|that)|painted (?:this|that|it)|made (?:this|that|it))",
    r"who (?:painted|made|created|is the (?:artist|painter) of|is the (?:artist|painter) behind) (?:this|that|it)(?: " + _NOUN + r")?",
    r"who is the (?:artist|painter)",
    r"when was " + _THIS + r"(?: " + _NOUN + r")? (?:painted|made|created)",
    r"what year (?:is|was) " + _THIS + r"(?: " + _NOUN + r")?(?: painted| made)?",
)]
_ABOUT = [re.compile(_P + p + r"[.?!]*$", re.I) for p in (
    r"(?:tell|teach|show) me (?:something |more |a bit |a little )?about " + _THIS + r" (?:painting|picture|artwork|art|piece|work|artist|painter)",
    r"(?:tell|teach) me about " + _THIS + r"(?: " + _NOUN + r")?",
    r"(?:what(?:'s| is) the story (?:of|behind) " + _THIS + r"(?: " + _NOUN + r")?)",
    r"(?:explain|describe) " + _THIS + " " + _NOUN,
    r"about " + _THIS + " " + _NOUN,
)]
_MORE = [re.compile(_P + p + r"[.?!]*$", re.I) for p in (
    r"(?:show|give|play|put on|find|get)(?: me)? (?:more|another|some more|other|a different|a similar|something) ?(?:paintings?|pictures?|art|artworks?|ones?)?"
    r" ?(?:like (?:this|that|it)|by (?:this|that|the same|him|her|them)(?: (?:artist|painter|one))?|from (?:this|that|the same) (?:artist|painter))",
    r"more (?:paintings? |pictures? |art |ones? )?(?:like (?:this|that|it)|by (?:this|that|the same|him|her|them)(?: (?:artist|painter))?)",
    r"another (?:one |painting |picture )?(?:like (?:this|that)|by (?:this|that|the same|him|her|them)(?: (?:artist|painter))?)",
)]


def match(text):
    """'which' | 'about' | 'more' | None."""
    t = " ".join((text or "").split())
    for kind, rxs in (("more", _MORE), ("about", _ABOUT), ("which", _WHICH)):
        if any(rx.match(t) for rx in rxs):
            return kind
    return None


def parse_title(raw):
    """'Stacks of Wheat | Claude Monet | 1890–91' -> {'t','a','y'} or None (the plain page title 'Art' is not a painting)."""
    parts = [p.strip() for p in (raw or "").split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return {"t": parts[0], "a": parts[1], "y": parts[2] if len(parts) > 2 else ""}


def load(path=None):
    try:
        with open(path or LIST) as f:
            items = json.load(f)
        return [i for i in items if isinstance(i, dict) and i.get("t")]
    except (OSError, ValueError):
        return []


def index_of(items, art):
    for n, i in enumerate(items, 1):
        if i.get("t") == art["t"] and i.get("a") == art["a"]:
            return n
    return None


def _say_year(y):
    y = (y or "").replace("–", " to ").replace("-", " to ")
    return f", {y}" if y else ""


def which_reply(art):
    return f"That's {art['t']}, by {art['a']}{_say_year(art.get('y'))}."


def about_prompt(art):
    year = f" ({art['y']})" if art.get("y") else ""
    return (f'Tell me about the painting "{art["t"]}" by {art["a"]}{year}. In about 60 words, as you would say it aloud: '
            "what it shows, why it matters, and one interesting fact. No lists.")


def more(art, items, rng=random):
    """-> (n, spoken reply): another painting by the same artist, else any other one."""
    same = [n for n, i in enumerate(items, 1) if i.get("a") == art["a"] and i.get("t") != art["t"]]
    if same:
        return rng.choice(same), f"Another one by {art['a']}."
    other = [n for n, i in enumerate(items, 1) if i.get("t") != art["t"]]
    if not other:
        return None, "I only have the one painting."
    return rng.choice(other), f"That's the only {art['a'].split()[-1]} I have. Here is something else."


def enabled():
    return os.environ.get("ECHO_ART_GUIDE", "on").lower() not in ("off", "0", "false", "no")
