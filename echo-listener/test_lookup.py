#!/usr/bin/env python3
"""Tests for echo_lookup. Run: python3 test_lookup.py"""
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_lookup as l


class Match(unittest.TestCase):
    def test_topics(self):
        for said, topic in (("What are the Morning Signals headlines?", "Morning Signals"),
                            ("give me the Morning Signals headlines", "Morning Signals"),
                            ("Morning Signals headlines", "Morning Signals"),
                            ("can you give me just the Morning Signals headlines", "Morning Signals"),
                            ("what's the latest on the Fed", "Fed"),
                            ("any news about Canada", "Canada"),
                            ("give me the latest news on AI", "AI"),
                            ("look up the Mars rover", "Mars rover"),
                            ("search the web for the best pizza in Springfield", "best pizza in Springfield"),
                            ("what happened with the election", "election"),
                            ("what's going on with Mars", "Mars"),
                            ("Hey Jarvis, what are the top stories from NPR today", "NPR")):
            self.assertEqual(l.match(said), topic, said)

    def test_left_to_other_routes(self):
        for said in ("give me the news today", "give me the news", "what are the headlines", "read me the headlines", "what's the weather",
                     "what's the weather forecast news", "search for Morning Signals on YouTube", "turn on the news", "play the news",
                     "tell me about this painting", "what's the latest", "what is the capital of France", "look up it", "show me the news on the tv",
                     "remind me to look up the news", "any news"):
            self.assertIsNone(l.match(said), said)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Search(unittest.TestCase):
    def test_results_are_tidied(self):
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return FakeResponse(json.dumps({"results": [
                {"title": "Story  one", "content": "Detail\nhere", "url": "https://www.example.com/a", "publishedDate": "2026-12-09T01:00:00"},
                {"title": "Story one", "content": "dup", "url": "https://other.com/x"},
                {"title": "Morning Signals - Wikipedia", "content": "w", "url": "https://en.wikipedia.org/wiki/Morning_Signals"},
                {"title": "Story two", "content": "x" * 500, "url": "https://news.org/b"},
                {"title": "Story three", "content": "", "url": ""}, {"title": "Story four", "content": "", "url": ""}]}).encode())
        got = l.search("Morning Signals", "http://x/search", opener)
        self.assertEqual([r["title"] for r in got], ["Story one", "Story two", "Story three", "Story four"])
        self.assertEqual((got[0]["text"], got[0]["source"], got[0]["date"]), ("Detail here", "example.com", "2026-12-09"))
        self.assertIn("q=latest+Morning+Signals+news", calls[0])
        self.assertEqual(len(got[1]["text"]), 220)
        self.assertIn("categories=news", calls[0])
        self.assertEqual(len(calls), 3)                       # nothing named the topic: the general search ran too

    def test_fresh_results_come_first_and_the_age_is_not_read_out(self):
        def opener(url, timeout):
            return FakeResponse(json.dumps({"results": [
                {"title": "Old page", "content": "Evergreen text", "url": "https://a.com"},
                {"title": "Fresh one", "content": "3 hours ago · Something happened", "url": "https://b.com"},
                {"title": "Fresh two", "content": "Dec 4, 2026 · Another thing", "url": "https://c.com"},
                {"title": "Another page", "content": "More", "url": "https://d.com"}]}).encode())
        got = l.search("x", "http://x/search", opener)
        self.assertEqual([r["title"] for r in got], ["Fresh one", "Fresh two", "Old page", "Another page"])
        self.assertEqual(got[0]["text"], "Something happened")

    def test_the_general_search_is_skipped_when_enough_results_name_the_topic(self):
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return FakeResponse(json.dumps({"results": [{"title": f"Mars news {i}", "content": "", "url": f"https://a{i}.com"} for i in range(6)]}).encode())
        got = l.search("Mars", "http://x/search", opener)
        self.assertEqual((len(calls), len(got)), (2, 6))

    def test_results_that_name_the_whole_topic_win(self):
        def opener(url, timeout):
            return FakeResponse(json.dumps({"results": [
                {"title": "Breaking news today", "content": "Generic", "url": "https://a.com"},
                {"title": "Morning Signals: The bridge opens", "content": "Show episode", "url": "https://b.com"},
                {"title": "More on morning signals", "content": "x", "url": "https://c.com"},
                {"title": "Ana and Theo", "content": "The Morning Signals hosts", "url": "https://d.com"},
                {"title": "Other generic", "content": "Nope", "url": "https://e.com"}]}).encode())
        got = l.search("Morning Signals", "http://x/search", opener)
        self.assertEqual([r["title"] for r in got], ["Morning Signals: The bridge opens", "More on morning signals", "Ana and Theo"])

    def test_headlines_of_a_show_also_search_its_latest_episode(self):
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return FakeResponse(b'{"results": []}')
        l.search("Morning Signals", "http://x/search", opener, news=True, media=True)
        self.assertTrue(any("latest+episode" in c for c in calls))
        calls.clear()
        l.search("Canada", "http://x/search", opener, news=True, media=False)
        self.assertFalse(any("latest+episode" in c for c in calls))
        self.assertTrue(l.wants_media("what are the Morning Signals headlines"))
        self.assertFalse(l.wants_media("any news about Canada"))

    def test_a_plain_lookup_is_one_general_search(self):
        calls = []

        def opener(url, timeout):
            calls.append(url)
            return FakeResponse(b'{"results": []}')
        l.search("Mars rover", "http://x/search", opener, news=False)
        self.assertEqual(len(calls), 1)
        self.assertIn("categories=general", calls[0])
        self.assertNotIn("time_range", calls[0])
        self.assertTrue(l.wants_news("what are the headlines on Mars"))
        self.assertFalse(l.wants_news("look up the Mars rover"))

    def test_a_dead_search_engine_gives_nothing(self):
        def opener(url, timeout):
            raise OSError("down")
        self.assertEqual(l.search("x", "http://x/search", opener), [])

    def test_prompt_and_titles(self):
        res = [{"title": "A story.", "text": "About it.", "source": "a.com"}, {"title": "B story", "text": "", "source": "b.com"}]
        m = l.messages("Mars", res)
        self.assertEqual([x["role"] for x in m], ["system", "user"])
        self.assertIn("Topic: Mars", m[1]["content"])
        self.assertIn("- A story. About it.", m[1]["content"])
        self.assertEqual(l.read_titles("Mars", res), "Here is what I found about Mars. First: A story. Second: B story.")


ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
 <title>Morning Signals</title>
 <entry><title>NEW BRIDGE OPENS: Was it worth the wait?</title><published>2026-12-11T14:37:00+00:00</published></entry>
 <entry><title>Old MILL Turns Into A Library</title><published>2026-12-10T18:30:00+00:00</published></entry>
</feed>"""
RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
 <item><title>Episode two</title><pubDate>Thu, 10 Dec 2026 10:00:00 GMT</pubDate></item><item><title>Episode one</title></item></channel></rss>"""


class Feeds(unittest.TestCase):
    def test_known_shows_are_matched_loosely(self):
        table = {"Morning Signals": {"url": "https://x/feed"}}
        for topic in ("Morning Signals", "morning signal", "the Morning Signals show", "Morning Signals podcast", "morning signals on youtube"):
            self.assertEqual(l.feed_for(topic, table), ("Morning Signals", "https://x/feed"), topic)
        for topic in ("Morning news", "signals", "Canada", "the Fed"):
            self.assertIsNone(l.feed_for(topic, table), topic)

    def test_the_config_file_adds_shows(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "feeds.json")
            with open(path, "w") as f:
                json.dump({"Rest Is Gardening": {"url": "https://example.com/feed.xml"}, "Bad": {"url": "http://insecure/feed"},
                           "Other": {"youtube": "UC123"}, "junk": 5}, f)
            old = l.FEEDS_FILE
            l.FEEDS_FILE = path
            try:
                table = l.feeds()
            finally:
                l.FEEDS_FILE = old
        self.assertEqual(table["Rest Is Gardening"]["url"], "https://example.com/feed.xml")
        self.assertEqual(table["Other"]["url"], "https://www.youtube.com/feeds/videos.xml?channel_id=UC123")
        self.assertNotIn("Bad", table)
        self.assertNotIn("junk", table)

    def test_parse_atom_and_rss(self):
        got = l.parse_feed(ATOM)
        self.assertEqual([i["title"] for i in got], ["NEW BRIDGE OPENS: Was it worth the wait?", "Old MILL Turns Into A Library"])
        self.assertEqual(got[0]["date"], "2026-12-11")
        self.assertEqual([i["title"] for i in l.parse_feed(RSS)], ["Episode two", "Episode one"])

    def test_hostile_or_broken_xml_is_refused(self):
        self.assertEqual(l.parse_feed(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><feed><entry><title>&a;</title></entry></feed>'), [])
        self.assertEqual(l.parse_feed(b"not xml at all"), [])
        self.assertEqual(l.parse_feed(b""), [])

    def test_fetch_and_prompts(self):
        got = l.fetch_feed("https://x/feed", lambda url, timeout: FakeResponse(ATOM))
        self.assertEqual(len(got), 2)

        def boom(url, timeout):
            raise OSError("down")
        self.assertEqual(l.fetch_feed("https://x/feed", boom), [])
        m = l.feed_messages("Morning Signals", got)
        self.assertIn("- Old MILL Turns Into A Library", m[1]["content"])
        self.assertEqual(l.feed_titles("Morning Signals", got), "The latest from Morning Signals. First: NEW BRIDGE OPENS: Was it worth the wait. Second: Old MILL Turns Into A Library.")


if __name__ == "__main__":
    unittest.main()
