"""Topic lookup by voice: "what are the Morning Signals headlines", "what's the latest on the Fed", "any news about
Canada", "look up the Mars rover". The topic goes to the local SearXNG search engine (127.0.0.1:18050, which asks public
search engines for it); the local model sums up the results, or the titles are read when it cannot. Only the topic
leaves this computer. "Give me the news" with no topic is echo_news (the dashboard's headlines). ECHO_LOOKUP=off
turns it off.
"""
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

URL = os.environ.get("ECHO_SEARX_URL", "http://127.0.0.1:18050/search")
MAX_RESULTS = 8
TIMEOUT_S = 10

_PRE = re.compile(r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you |would you |i want |i'?d like |i would like |just )*", re.I)
_V = r"(?:what(?:'s| is| are)|give me|tell me|read me|get me|find me|find|pull up|show me|any|do you have)"
_KIND = r"(?:news|headlines?|stories|updates?|episodes?|videos?|segments?)"
_ADJ = r"(?:latest |top |recent |current |today'?s |new |newest |breaking |most recent )*"
_TAIL = re.compile(r"(?:\s+(?:today|this week|this morning|right now|please|for me|now|lately|recently))+$", re.I)
_PATTERNS = [re.compile(p, re.I) for p in (
    r"^" + _V + r"\s+(?:the |some |any )?" + _ADJ + _KIND + r"\s+(?:on|about|from|for|with|regarding|of)\s+(?P<t>.+)$",
    r"^" + _V + r"\s+(?:the |some |any )?(?P<t>.+?)\s+" + _KIND + r"$",
    r"^(?:what(?:'s| is| are)|tell me)\s+(?:the )?(?:latest|new|newest|most recent)\s+(?:on|about|with|from)\s+(?P<t>.+)$",
    r"^what(?:'s| is| has)? (?:happening|going on|new|up)\s+(?:with|in|on|at)\s+(?P<t>.+)$",
    r"^what happened (?:with|to|in|at)\s+(?P<t>.+)$",
    r"^(?:look up|search(?: the (?:web|internet))?(?: online)?(?: for)?|google|look into|find out about)\s+(?P<t>.+)$",
    r"^(?:the )?" + _ADJ + r"news\s+(?:on|about|from)\s+(?P<t>.+)$",
    r"^(?:the )?(?P<t>.+?)\s+(?:headlines|news)$",
)]
_GENERIC = {"", "the", "top", "latest", "today", "todays", "today's", "morning", "daily", "current", "breaking", "new", "news", "headlines",
            "the news", "the headlines", "some", "any", "recent", "this morning", "right now"}
_REJECT_START = re.compile(r"^(?:this|that|it|them|him|her|me|us|my|our|these|those|here|there)\b|^(?:turn|play|open|put|show|start|go|switch|watch|set|mute|stop|"
                           r"unmute|pause|resume|skip|leave|read|clear|learn|remind|add|remove|delete|call|text|send)\b", re.I)
_REJECT_ANY = re.compile(r"\b(?:weather|forecast|temperature|timer|alarm|reminder|shopping list|calendar|agenda|volume|channel|"
                         r"(?:on|in|with) (?:the )?(?:tv|t v|television|youtube|netflix|hulu|spotify|disney|plex|prime video|apple tv|max|onn))\b", re.I)


def enabled():
    return os.environ.get("ECHO_LOOKUP", "on").lower() not in ("off", "0", "false", "no")


def match(text):
    """The topic to look up, or None."""
    t = _PRE.sub("", " ".join((text or "").split())).strip(" .?!,")
    t = re.sub(r"^(?:hey )?jarvis[,.]? ", "", t, flags=re.I)
    for rx in _PATTERNS:
        m = rx.match(t)
        if not m:
            continue
        topic = _TAIL.sub("", m.group("t")).strip(" .?!,'\"")
        topic = re.sub(r"^(?:just |only |the |some |any )+", "", topic, flags=re.I)
        if (topic.lower() in _GENERIC or _REJECT_START.match(topic) or _REJECT_ANY.search(t)
                or len(topic.split()) > 8 or len(topic) < 2):
            return None
        return topic[:80]
    return None


_NEWSY = re.compile(r"\b(?:news|headlines?|latest|happening|going on|happened|stories|episodes?|updates?|new)\b", re.I)
_AGO = re.compile(r"^(?:\d+ (?:minute|hour|day|week)s? ago|[A-Z][a-z]{2} \d{1,2}, \d{4}) ?[·\-–] ?")


def wants_news(text):
    """True when the person asked for news (fresh results first), False for a plain "look up X"."""
    return bool(_NEWSY.search(text or ""))


_MEDIA = re.compile(r"\b(?:headlines?|episodes?|videos?|segments?)\b", re.I)


def wants_media(text):
    """True for "the X headlines / episodes / videos": X is probably a show or channel, so its recent episodes are searched too."""
    return bool(_MEDIA.search(text or ""))


def search(topic, url=None, opener=urllib.request.urlopen, news=True, media=False):
    """[{'title', 'text', 'source', 'date', 'fresh'}] from SearXNG. News: "latest <topic> news" over the last day and the topic itself
    over the last week (then the general results when that gives too little). Results that name the whole topic come first,
    then those that say how old they are."""
    plans = ([(f"latest {topic} news", "news", "day"), (topic, "news", "week")]
             + ([(f"{topic} latest episode", "general", "week")] if media else []) + [(topic, "general", "week")]
             if news else [(topic, "general", "")])
    phrase = topic.lower()
    out, seen = [], set()
    for n, (q, cats, rng) in enumerate(plans):
        if n == len(plans) - 1 and n >= 2 and sum(r["named"] for r in out) >= 4:
            break
        params = {"q": q, "format": "json", "categories": cats}
        if rng:
            params["time_range"] = rng
        try:
            with opener(f"{url or URL}?{urllib.parse.urlencode(params)}", timeout=TIMEOUT_S) as r:
                data = json.load(r)
        except (OSError, ValueError):
            continue
        for x in data.get("results", []):
            title = " ".join(str(x.get("title", "")).split())
            key = re.sub(r"\W+", "", title.lower())[:60]
            if not title or key in seen or "wikipedia" in str(x.get("url", "")) and "wikipedia" not in phrase:
                continue
            seen.add(key)
            host = urllib.parse.urlsplit(str(x.get("url", ""))).hostname or ""
            text = " ".join(str(x.get("content", "")).split())
            out.append({"title": title, "text": _AGO.sub("", text)[:220], "source": host.removeprefix("www."),
                        "date": str(x.get("publishedDate") or "")[:10], "fresh": bool(_AGO.match(text)) or bool(x.get("publishedDate")),
                        "named": phrase in (title + " " + text).lower()})
    if sum(r["named"] for r in out) >= 3:
        out = [r for r in out if r["named"]]      # a show or a name: drop the results that only share a word or two with it
    out.sort(key=lambda r: not r["fresh"])        # stable: the engines' order inside each group
    return out[:MAX_RESULTS]


LOOKUP_SYSTEM = ("You answer a spoken question using ONLY the search results given. Say what the results show about the topic in three short "
                 "sentences (under 25 words each), in plain spoken English: no lists, no numbers, no markdown, no web addresses. "
                 "Do not add facts that are not in the results. If they do not really cover the topic, say you could not find much.")


def messages(topic, results):
    body = "\n".join(f"- {r['title'].rstrip('.')}. {r['text']}".rstrip() for r in results)
    return [{"role": "system", "content": LOOKUP_SYSTEM}, {"role": "user", "content": f"Topic: {topic}\nSearch results:\n{body}"}]


def read_titles(topic, results, count=3):
    first = [f"{n}: {r['title'].rstrip('.')}" for n, r in zip(("First", "Second", "Third", "Fourth"), results[:count])]
    return f"Here is what I found about {topic}. " + ". ".join(first) + "."


# ---- shows and channels with a feed of their own (search engines only find a show's home pages, not its episodes)
FEEDS_FILE = os.environ.get("ECHO_LOOKUP_FEEDS", os.path.expanduser("~/.config/echo-lookup/feeds.json"))
YOUTUBE_FEED = "https://www.youtube.com/feeds/videos.xml?channel_id="
BUILTIN_FEEDS = {}      # yours go into FEEDS_FILE, see feeds()
MAX_FEED_BYTES = 400_000


def _norm(s):
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split())


def feeds():
    """{name: {'url'}} from the built-in list plus ~/.config/echo-lookup/feeds.json: {"Show name": {"youtube": "UC..."}} or
    {"Show name": {"url": "https://..."}} (an Atom or RSS feed; https only)."""
    raw = dict(BUILTIN_FEEDS)
    try:
        with open(FEEDS_FILE) as f:
            extra = json.load(f)
        if isinstance(extra, dict):
            raw.update({k: v for k, v in extra.items() if isinstance(v, dict)})
    except (OSError, ValueError):
        pass
    out = {}
    for name, v in raw.items():
        url = YOUTUBE_FEED + urllib.parse.quote(str(v["youtube"])) if v.get("youtube") else str(v.get("url", ""))
        if url.startswith("https://"):
            out[name] = {"url": url}
    return out


def feed_for(topic, table=None):
    """(name, url) when the topic is one of the known shows, else None. Matches "Morning Signal", "morning signals show", ..."""
    t = _norm(topic)
    for name, v in (table if table is not None else feeds()).items():
        n = _norm(name)
        if n and (t == n or t.startswith(n + " ") or t.endswith(" " + n) or f" {n} " in f" {t} "):
            return name, v["url"]
    return None


def parse_feed(data):
    """[{'title', 'date'}] newest first from Atom or RSS bytes. Untrusted XML: anything with a DOCTYPE or entity is refused."""
    if b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        return []
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    out = []
    for e in root.iter():
        tag = e.tag.rsplit("}", 1)[-1]
        if tag not in ("entry", "item"):
            continue
        kids = {c.tag.rsplit("}", 1)[-1]: (c.text or "") for c in e}
        title = " ".join(kids.get("title", "").split())
        if title:
            out.append({"title": title, "date": (kids.get("published") or kids.get("updated") or kids.get("pubDate") or "")[:10]})
    return out


def fetch_feed(url, opener=urllib.request.urlopen, count=10):
    try:
        with opener(url, timeout=TIMEOUT_S) as r:
            data = r.read(MAX_FEED_BYTES)
    except (OSError, ValueError):
        return []
    return parse_feed(data)[:count]


FEED_SYSTEM = ("You summarise what a show or channel has covered lately, from the titles of its latest videos only (newest first). "
               "Say what the main topics are in three short sentences (under 25 words each), in plain spoken English: no lists, no "
               "numbers, no markdown. Turn shouting titles into normal sentences. Do not add anything that is not in the titles.")


def feed_messages(name, items):
    body = "\n".join(f"- {i['title']}" for i in items)
    return [{"role": "system", "content": FEED_SYSTEM}, {"role": "user", "content": f"{name}, latest videos:\n{body}"}]


def feed_titles(name, items, count=4):
    first = [f"{n}: {i['title'].rstrip('.?! ')}" for n, i in zip(("First", "Second", "Third", "Fourth", "Fifth"), items[:count])]
    return f"The latest from {name}. " + ". ".join(first) + "."
