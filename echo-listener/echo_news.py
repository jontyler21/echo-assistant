"""Spoken headlines: "give me the news", "what's in the news today", "read the headlines" read the top headlines
from the file the dashboard's news card shows (www/news.json, refreshed about every 15 minutes). A question about a
topic ("the news on the election") is not taken: it goes on to the AI path as before. ECHO_NEWS=off turns it off.
"""
import json
import os
import re
import time

PATH = os.environ.get("ECHO_NEWS_FILE") or os.path.join(os.path.expanduser(os.environ.get("ECHO_HA_CONFIG_DIR", "~/homeassistant")), "www", "news.json")
COUNT = 5
STALE_S = 4 * 3600
ORD = ["First", "Second", "Third", "Fourth", "Fifth", "Sixth", "Seventh"]

_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you |would you )?"
_ASK = r"(?:(?:give|tell|read|show|get|bring|find)(?: me| us)?(?: up)?|what(?:'s| is| are)|any|let me hear|i want|i would like|do you have)"
_NEWS = re.compile(_P + _ASK + r"(?: (?:out|back|up))?(?: (?:the|today'?s|this morning'?s|some|any|my|our))* ?(?:top |latest |daily |morning |current )*"
                   r"(?:news|headlines?)(?: (?:today|this morning|right now|for today|please|now|for me))*[.?!]*$", re.I)
_BARE = re.compile(_P + r"(?:the |today'?s )?(?:news|headlines)(?: (?:today|this morning|please|now))*[.?!]*$", re.I)
_WHATS_IN = re.compile(_P + r"what(?:'s| is| are)(?: going on| happening| in| making)(?: in)? the (?:news|headlines)(?: (?:today|this morning|now))*[.?!]*$", re.I)


def enabled():
    return os.environ.get("ECHO_NEWS", "on").lower() not in ("off", "0", "false", "no")


def match(text):
    """'brief' (the news: the local model sums it up), 'read' (the headlines: read the titles out), or None."""
    t = " ".join((text or "").split())
    if not (_NEWS.match(t) or _BARE.match(t) or _WHATS_IN.match(t)):
        return None
    return "read" if re.search(r"\bheadlines?\b", t, re.I) else "brief"


def _line(item):
    title = " ".join(str(item.get("title", "")).split()).rstrip(".")
    src = " ".join(str(item.get("source", "")).split())
    return f"{title}, from {src}." if src else f"{title}."


def handle(path=None, now=None, count=COUNT):
    """The spoken reply."""
    try:
        with open(path or PATH) as f:
            d = json.load(f)
        items = [i for i in d.get("items", []) if i.get("title")][:count]
        updated = float(d.get("updated") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return "I cannot read the headlines right now."
    if not items:
        return "There are no headlines right now."
    now = time.time() if now is None else now
    age = now - updated if updated else 0
    head = "Here are the top headlines."
    if age > STALE_S:
        head = f"The headlines may be old. They are from {int(age // 3600)} hours ago."
    return " ".join([head] + [f"{ORD[n]}: {_line(i)}" for n, i in enumerate(items)])


def items(path=None, count=8):
    """[{'title', 'source', 'desc'}] from the headline file, or [] when it cannot be read."""
    try:
        with open(path or PATH) as f:
            raw = json.load(f).get("items", [])
        return [{"title": " ".join(str(i["title"]).split()), "source": str(i.get("source", "")),
                 "desc": " ".join(str(i.get("desc", "")).split())[:200]} for i in raw if i.get("title")][:count]
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return []


BRIEF_SYSTEM = ("You read the news aloud on a smart display. Use ONLY the stories given; add no facts, names or numbers that are not in them. "
                "Cover the first three stories, in the order given, one short sentence each (under 22 words), in plain spoken English: "
                "no lists, no numbers, no markdown, no source names.")


def brief_messages(stories):
    body = "\n".join(f"- {s['title'].rstrip('.')}. {s['desc']}".rstrip() for s in stories)
    return [{"role": "system", "content": BRIEF_SYSTEM}, {"role": "user", "content": "Today's stories:\n" + body}]
