#!/usr/bin/env python3 -I
"""Fetch RSS feeds and write merged headlines to news.json for the dashboard.

Polite by design (runs every 15 min from Home Assistant):
- article pages are fetched once and cached by URL (news_cache.json); the cache
  is pruned to URLs still present in a feed
- at most MAX_NEW_ARTICLES new article pages per run, and a wall-clock budget
- PER_HOST_DELAY seconds between requests to the same host
- a 429/403/503 (or repeated failures) stops that host for this run and sets a
  cooldown (1 h, doubling to 6 h, or Retry-After if longer) kept in the cache
- feeds use conditional GET (ETag / Last-Modified); a feed that is cooling down
  or failing serves its last cached items
- feeds carrying full text (content:encoded / Atom content) need no page fetch

Usage: fetch_news.py [--out-dir DIR]   (news.json and news_cache.json go in DIR)
"""
import json, os, re, sys, time, urllib.request, urllib.error
from collections import Counter
from urllib.parse import urljoin, urlsplit
from html import unescape
from xml.etree import ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

def strip_html(text):
    text = re.sub(r'<[^>]+>', ' ', text)
    text = unescape(text)
    return re.sub(r'\s+', ' ', text).strip()

# "pages": False means the feed carries full text and no video, so article
# pages are never fetched for it.
FEEDS = [
    {"url": "https://phys.org/rss-feed/", "source": "Phys.org", "tag": "SCI"},
    {"url": "https://techxplore.com/rss-feed/", "source": "TechXplore", "tag": "TECH"},
    {"url": "https://medicalxpress.com/rss-feed/", "source": "MedicalXpress", "tag": "MED"},
    # NBC Nightly News: nearly every item carries a direct HLS clip (H.264/AAC, CORS *).
    # Its pages are video pages with no <p> body text, so they are not fetched.
    {"url": "https://feeds.nbcnews.com/nbcnews/public/nightly-news", "source": "NBC News", "tag": "NBC", "pages": False},
    # Full-text feeds, added 2026-11-19 while the Science X sites (Phys.org,
    # TechXplore, MedicalXpress) answer 429 with a bot-check page
    {"url": "https://theconversation.com/us/health/articles.atom", "source": "The Conversation", "tag": "CONV", "pages": False},
    {"url": "https://theconversation.com/us/technology/articles.atom", "source": "The Conversation", "tag": "CONV", "pages": False},
    {"url": "https://news.mit.edu/rss/research", "source": "MIT News", "tag": "MIT", "pages": False},
]

MRSS = "{http://search.yahoo.com/mrss/}"
CONTENT_ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"

# /config inside the Home Assistant container, the bind-mount source on the host
CONFIG_DIR = "/config" if os.path.isdir("/config/www") else os.path.expanduser(os.environ.get("ECHO_HA_CONFIG_DIR", "~/homeassistant"))
OUT_DIR = os.path.join(CONFIG_DIR, "www")
CACHE_DIR = CONFIG_DIR      # not under www/, which is served publicly
MAX_ITEMS = 30
TIMEOUT = 15
ARTICLE_TIMEOUT = 10
MAX_NEW_ARTICLES = 6        # new article pages per run, all hosts together
RUN_BUDGET = 40             # seconds; HA shell_command kills the run at 60
PER_HOST_DELAY = 3.0        # seconds between requests to the same host
COOLDOWN_MIN = 3600
COOLDOWN_MAX = 6 * 3600
HOST_FAIL_LIMIT = 2         # failures in one run before a host is backed off
FULLTEXT_MIN = 400          # feed content shorter than this is not "full text"
USER_AGENT = ("Mozilla/5.0 (compatible; HomeDashboardNewsReader/2.0; "
              "personal home dashboard, polls RSS every 15 min, caches articles)")


class Blocked(Exception):
    pass


class Fetcher:
    """HTTP GET with per-host spacing, failure counting and cooldowns."""

    def __init__(self, hosts_state):
        self.hosts = hosts_state            # persisted: {host: {"until", "backoff"}}
        self.last = {}                      # host -> time of last request
        self.fails = Counter()
        self.blocked = set()                # hosts stopped for this run
        self.count = Counter()              # requests made per host
        self.kinds = Counter()              # (host, "feed"/"page") counts

    def usable(self, host):
        if host in self.blocked:
            return False
        st = self.hosts.get(host)
        return not (st and st.get("until", 0) > time.time())

    def _back_off(self, host, retry_after=0, why=""):
        st = self.hosts.get(host) or {}
        prev = st.get("backoff", 0)
        backoff = min(COOLDOWN_MAX, prev * 2) if prev else COOLDOWN_MIN
        wait = max(backoff, min(retry_after, 24 * 3600))
        self.hosts[host] = {"until": int(time.time() + wait), "backoff": backoff, "why": why}
        self.blocked.add(host)
        print(f"  BACKOFF {host}: {why}; skipping it for {wait // 60} min", file=sys.stderr)

    def get(self, url, kind, timeout, extra_headers=None):
        """Return (status, headers, body). Raises Blocked if the host is off limits."""
        host = urlsplit(url).hostname or ""
        if not self.usable(host):
            raise Blocked(host)
        wait = self.last.get(host, 0) + PER_HOST_DELAY - time.time()
        if wait > 0:
            time.sleep(wait)
        headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"}
        headers.update(extra_headers or {})
        self.count[host] += 1
        self.kinds[(host, kind)] += 1
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                status, hdrs = resp.status, resp.headers
        except urllib.error.HTTPError as e:
            status, hdrs, body = e.code, e.headers, b""
        except Exception as e:
            self.last[host] = time.time()
            self.fails[host] += 1
            if self.fails[host] >= HOST_FAIL_LIMIT:
                self._back_off(host, why=f"{self.fails[host]} failures, last: {e}")
            raise
        self.last[host] = time.time()
        if status in (429, 403, 503):
            self._back_off(host, parse_retry_after(hdrs.get("Retry-After")), f"HTTP {status}")
            raise Blocked(host)
        if status >= 500:
            self.fails[host] += 1
            if self.fails[host] >= HOST_FAIL_LIMIT:
                self._back_off(host, why=f"{self.fails[host]} failures, last HTTP {status}")
        elif status < 400 and host in self.hosts:
            del self.hosts[host]            # host is healthy again
        return status, hdrs, body


def parse_retry_after(value):
    if not value:
        return 0
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        return max(0, int(parsedate_to_datetime(value).timestamp() - time.time()))
    except Exception:
        return 0


def html_paragraphs(html):
    """Readable body text from HTML: <p> contents over 30 chars, first 20, blank-line joined."""
    texts = []
    for p in re.findall(r'<p[^>]*>(.*?)</p>', html, re.DOTALL | re.IGNORECASE):
        clean = strip_html(p)
        if len(clean) > 30:
            texts.append(clean)
    return "\n\n".join(texts[:20])


def video_kind(url, mime=""):
    """Classify a video URL as mp4, hls or youtube; None if not directly playable."""
    if not url or not url.startswith("http"):
        return None
    u = url.lower().split("?")[0]
    mime = (mime or "").lower()
    if u.endswith(".m3u8") or "mpegurl" in mime:
        return "hls"
    if u.endswith(".mp4") or u.endswith(".m4v") or mime == "video/mp4":
        return "mp4"
    if youtube_id(url):
        return "youtube"
    return None


def youtube_id(url):
    m = re.search(r'(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=|v/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})', url or "")
    return m.group(1) if m else None


def make_video(url, mime="", poster=""):
    kind = video_kind(url, mime)
    if not kind:
        return None
    if kind == "youtube":
        url = "https://www.youtube-nocookie.com/embed/" + youtube_id(url)
    return {"url": url, "type": kind, "poster": poster or ""}


def pick_video(cands):
    """Prefer direct mp4/hls over YouTube embeds."""
    for want in ("mp4", "hls", "youtube"):
        for v in cands:
            if v and v["type"] == want:
                return v
    return None


def rss_video(item):
    """Video from RSS media tags: media:content / media:group, enclosure, media:player."""
    poster = ""
    th = item.find(".//" + MRSS + "thumbnail")
    if th is not None:
        poster = th.get("url", "")
    cands = []
    for mc in item.iter(MRSS + "content"):
        url = mc.get("url", "")
        mime = mc.get("type", "")
        if mc.get("medium") == "video" or mime.startswith("video/") or "mpegurl" in mime.lower() or video_kind(url):
            cth = mc.find(MRSS + "thumbnail")
            cands.append(make_video(url, mime, cth.get("url", "") if cth is not None else poster))
    for enc in item.findall("enclosure"):
        mime = enc.get("type", "")
        if mime.startswith("video/") or "mpegurl" in mime.lower():
            cands.append(make_video(enc.get("url", ""), mime, poster))
    for pl in item.iter(MRSS + "player"):
        cands.append(make_video(pl.get("url", ""), "", poster))
    return pick_video(cands)


def _meta(html, prop):
    m = re.search(r'<meta[^>]+(?:property|name)=["\']' + re.escape(prop) + r'["\'][^>]*content=["\']([^"\']+)', html, re.IGNORECASE) \
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']' + re.escape(prop) + r'["\']', html, re.IGNORECASE)
    return unescape(m.group(1)) if m else ""


def page_video(html, base):
    """Video from an article page: og:video, <video>/<source>, raw mp4/m3u8 links, YouTube embeds."""
    poster = _meta(html, "og:image")
    if poster:
        poster = urljoin(base, poster)
    cands = []
    vtype = _meta(html, "og:video:type")
    for prop in ("og:video:secure_url", "og:video:url", "og:video"):
        u = _meta(html, prop)
        if u:
            cands.append(make_video(urljoin(base, u), vtype, poster))
    for tag in re.findall(r'<(?:video|source)\b[^>]*>', html, re.IGNORECASE):
        src = re.search(r'\ssrc=["\']([^"\']+)', tag)
        if not src:
            continue
        mime = re.search(r'\stype=["\']([^"\']+)', tag)
        vposter = re.search(r'\sposter=["\']([^"\']+)', tag)
        cands.append(make_video(urljoin(base, unescape(src.group(1))), mime.group(1) if mime else "",
                                urljoin(base, vposter.group(1)) if vposter else poster))
    if not any(cands):
        # Last resort: bare mp4/m3u8 links in page scripts (lower trust, may be ads)
        for u in re.findall(r'https?://[^\s"\'<>\\]+?\.(?:mp4|m3u8)(?:\?[^\s"\'<>\\]*)?', html, re.IGNORECASE)[:5]:
            cands.append(make_video(unescape(u), "", poster))
    for u in re.findall(r'<iframe[^>]+src=["\']([^"\']*(?:youtube(?:-nocookie)?\.com/embed/|youtu\.be/)[^"\']*)', html, re.IGNORECASE):
        cands.append(make_video(urljoin(base, unescape(u)), "", poster))
    return pick_video(cands)


def fetch_article(fetcher, url):
    """Fetch an article page; return (body text, video dict or None, cacheable).

    Raises Blocked when the host is cooling down. cacheable is False for
    transient failures so the page is tried again on a later run.
    """
    try:
        status, _, raw = fetcher.get(url, "page", ARTICLE_TIMEOUT)
    except Blocked:
        raise
    except Exception:
        return "", None, False
    if status >= 400:
        return "", None, status < 500       # 404/410: remember; 5xx: retry later
    html = raw.decode("utf-8", errors="replace")
    video = page_video(html, url)
    # Look for <article> content first, fall back to all <p> tags
    article_match = re.search(r'<article[^>]*>(.*?)</article>', html, re.DOTALL | re.IGNORECASE)
    return html_paragraphs(article_match.group(1) if article_match else html), video, True


def parse_feed(feed, data):
    items = []
    root = ET.fromstring(data)
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"

    # RSS 2.0
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = item.findtext("pubDate") or ""
        desc = (item.findtext("description") or "").strip()
        if not title:
            continue
        ts = 0
        if pub:
            try:
                ts = int(parsedate_to_datetime(pub).timestamp())
            except Exception:
                pass
        clean_desc = strip_html(desc)
        entry = {
            "title": title,
            "link": link,
            "source": feed["source"],
            "tag": feed["tag"],
            "ts": ts,
            "desc": clean_desc[:500] if clean_desc else "",
        }
        video = rss_video(item)
        if video:
            entry["video"] = video
        full = html_paragraphs(item.findtext(CONTENT_ENCODED) or "")
        if len(full) >= FULLTEXT_MIN:
            entry["_full"] = full
        items.append(entry)

    # Atom
    for entry in root.iter(ns + "entry"):
        title = (entry.findtext(ns + "title") or "").strip()
        link_el = entry.find(ns + "link[@rel='alternate']")
        if link_el is None:
            link_el = entry.find(ns + "link")
        link = link_el.get("href", "") if link_el is not None else ""
        updated = entry.findtext(ns + "published") or entry.findtext(ns + "updated") or ""
        summary = (entry.findtext(ns + "summary") or "").strip()
        if not title:
            continue
        ts = 0
        if updated:
            try:
                ts = int(datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp())
            except Exception:
                pass
        clean_summary = strip_html(summary)
        e = {
            "title": title,
            "link": link,
            "source": feed["source"],
            "tag": feed["tag"],
            "ts": ts,
            "desc": clean_summary[:500] if clean_summary else "",
        }
        video = rss_video(entry)
        if video:
            e["video"] = video
        full = html_paragraphs(entry.findtext(ns + "content") or "")
        if len(full) >= FULLTEXT_MIN:
            e["_full"] = full
        items.append(e)
    return items


def fetch_feed(fetcher, feed, feed_cache):
    """Return the feed's items, using a conditional GET and the cached copy. fetcher None: no time left, the cached copy only."""
    url = feed["url"]
    cached = feed_cache.get(url) or {}
    if fetcher is None:
        print(f"  {feed['source']}: out of time; using {len(cached.get('items', []))} cached items", file=sys.stderr)
        return cached.get("items", [])
    headers = {}
    if cached.get("items") is not None:
        if cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        if cached.get("last_modified"):
            headers["If-Modified-Since"] = cached["last_modified"]
    try:
        status, hdrs, data = fetcher.get(url, "feed", TIMEOUT, headers)
        if status == 304:
            print(f"  {feed['source']}: not modified")
            return cached.get("items", [])
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        items = parse_feed(feed, data)
        feed_cache[url] = {
            "etag": hdrs.get("ETag", ""),
            "last_modified": hdrs.get("Last-Modified", ""),
            "fetched": int(time.time()),
            "items": items,
        }
        return items
    except Blocked as b:
        print(f"  {feed['source']}: host {b} cooling down; using {len(cached.get('items', []))} cached items", file=sys.stderr)
    except Exception as e:
        print(f"  WARN: {feed['source']}: {e}; using {len(cached.get('items', []))} cached items", file=sys.stderr)
    return cached.get("items", [])


def load_cache(path):
    try:
        with open(path) as f:
            c = json.load(f)
        if isinstance(c, dict):
            for k in ("articles", "hosts", "feeds"):
                if not isinstance(c.get(k), dict):
                    c[k] = {}
            return c
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  WARN: cache unreadable ({e}); starting fresh", file=sys.stderr)
    return {"articles": {}, "hosts": {}, "feeds": {}}


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def main():
    out_dir, cache_dir = OUT_DIR, CACHE_DIR
    args = sys.argv[1:]
    if args[:1] == ["--out-dir"] and len(args) >= 2:
        out_dir = cache_dir = args[1]
    elif args:
        sys.exit("usage: fetch_news.py [--out-dir DIR]")
    out_path = os.path.join(out_dir, "news.json")
    cache_path = os.path.join(cache_dir, "news_cache.json")
    started = time.time()

    cache = load_cache(cache_path)
    fetcher = Fetcher(cache["hosts"])
    pages_ok = {f["url"]: f.get("pages", True) for f in FEEDS}

    all_items = []
    live_feeds = set()
    for feed in FEEDS:
        live_feeds.add(feed["url"])
        in_time = time.time() - started < RUN_BUDGET       # sites that do not answer must not keep the run from writing its files
        items = [dict(i) for i in fetch_feed(fetcher if in_time else None, feed, cache["feeds"])]
        for i in items:
            i["_pages"] = pages_ok[feed["url"]]
        print(f"  {feed['source']}: {len(items)} items")
        all_items.extend(items)
    for url in list(cache["feeds"]):
        if url not in live_feeds:
            del cache["feeds"][url]

    # Some feeds (NBC) repeat an item; keep the first copy of each link
    seen_links = set()
    deduped = []
    for item in all_items:
        key = item.get("link") or item["title"]
        if key in seen_links:
            continue
        seen_links.add(key)
        deduped.append(item)
    all_items = deduped
    all_items.sort(key=lambda x: x["ts"], reverse=True)

    # Guarantee at least MIN_PER_SOURCE items from each source
    MIN_PER_SOURCE = 5
    by_source = {}
    for item in all_items:
        by_source.setdefault(item["tag"], []).append(item)
    for tag in by_source:
        by_source[tag].sort(key=lambda x: x["ts"], reverse=True)

    merged = []
    used = set()
    # First pass: reserve slots per source
    for tag, items in by_source.items():
        for item in items[:MIN_PER_SOURCE]:
            merged.append(item)
            used.add(id(item))
    # Second pass: fill remaining slots by recency
    remaining = [i for i in all_items if id(i) not in used]
    remaining.sort(key=lambda x: x["ts"], reverse=True)
    merged.extend(remaining[:MAX_ITEMS - len(merged)])
    merged.sort(key=lambda x: x["ts"], reverse=True)
    all_items = merged[:MAX_ITEMS]

    # Bodies and page videos for the chosen stories: cache first, then the
    # feed's own full text, then (budget and host permitting) the article page.
    articles = cache["articles"]
    new_fetches = 0
    deferred = 0
    for item in all_items:
        link = item.get("link", "")
        full = item.pop("_full", "")
        want_page = item.pop("_pages", True) and link.startswith("http")
        hit = articles.get(link)
        if hit is None and want_page and not (full and item.get("video")):
            host = urlsplit(link).hostname or ""
            if (new_fetches < MAX_NEW_ARTICLES and time.time() - started < RUN_BUDGET
                    and fetcher.usable(host)):
                new_fetches += 1
                try:
                    body, video, cacheable = fetch_article(fetcher, link)
                    if cacheable:
                        hit = {"body": body, "video": video, "fetched": int(time.time())}
                        articles[link] = hit
                except Blocked:
                    pass
            else:
                deferred += 1
        body = full or (hit or {}).get("body") or ""
        video = (hit or {}).get("video")
        if video and "video" not in item:
            item["video"] = video
        if body:
            item["body"] = body
        elif item.get("desc"):
            item["body"] = item["desc"]

    # Prune cached articles whose URL is in no feed any more
    known = {i.get("link") for f in cache["feeds"].values() for i in f.get("items", [])}
    known.update(i.get("link") for i in all_items)
    for url in list(articles):
        if url not in known:
            del articles[url]

    out = {
        "updated": int(time.time()),
        "items": all_items,
    }
    write_json(out_path, out)
    write_json(cache_path, cache)
    print(f"Wrote {len(all_items)} items to {out_path} ({sum(1 for i in all_items if i.get('video'))} with video)")
    pages = sum(n for (h, k), n in fetcher.kinds.items() if k == "page")
    print(f"Requests: {sum(fetcher.count.values())} ({pages} article pages, {deferred} pages deferred, "
          f"{len(articles)} cached, {time.time() - started:.1f}s)")
    for host in sorted(set(h for h, _ in fetcher.kinds) | set(cache["hosts"])):
        st = cache["hosts"].get(host)
        cool = f"  cooldown until {datetime.fromtimestamp(st['until']).strftime('%H:%M')}" if st else ""
        print(f"  {host}: feed={fetcher.kinds[(host, 'feed')]} page={fetcher.kinds[(host, 'page')]}{cool}")

if __name__ == "__main__":
    main()
