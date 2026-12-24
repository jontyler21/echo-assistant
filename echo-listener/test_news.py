#!/usr/bin/env python3
"""Tests for echo_news. Run: python3 test_news.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_news as n


class Match(unittest.TestCase):
    def test_asks_for_the_news(self):
        for t in ("Give me the news today", "Can you give me the news today?", "give me the headlines", "what's in the news", "What's the news",
                  "read me the headlines", "tell me the news", "any news today", "what are the headlines", "the news", "news today",
                  "what's happening in the news", "Hey Jarvis, give me the latest news"):
            self.assertTrue(n.match(t), t)

    def test_news_is_summed_up_and_headlines_are_read(self):
        self.assertEqual(n.match("give me the news today"), "brief")
        self.assertEqual(n.match("what's in the news"), "brief")
        self.assertEqual(n.match("read me the headlines"), "read")
        self.assertEqual(n.match("what are the headlines"), "read")

    def test_topics_and_other_speech_go_elsewhere(self):
        for t in ("what's the latest news on the election", "give me the news about Canada", "news about the dog", "play the news on youtube",
                  "turn on the news", "play the news", "what is the weather", "tell me a joke", "leave a note give me the news", "show me the news on the tv"):
            self.assertFalse(n.match(t), t)


class Reply(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = os.path.join(t.name, "news.json")

    def write(self, items, updated):
        with open(self.path, "w") as f:
            json.dump({"updated": updated, "items": items}, f)

    def test_reads_the_top_five(self):
        self.write([{"title": f"Story {i}.", "source": "Nature"} for i in range(9)], 1000)
        r = n.handle(self.path, now=1100)
        self.assertTrue(r.startswith("Here are the top headlines. First: Story 0, from Nature. Second: Story 1, from Nature."))
        self.assertIn("Fifth: Story 4, from Nature.", r)
        self.assertNotIn("Story 5", r)

    def test_old_file_says_so_and_bad_file_is_handled(self):
        self.write([{"title": "Old story", "source": ""}], 1000)
        r = n.handle(self.path, now=1000 + 7 * 3600)
        self.assertIn("may be old. They are from 7 hours ago.", r)
        self.assertIn("First: Old story.", r)
        self.assertEqual(n.handle(self.path + ".missing"), "I cannot read the headlines right now.")
        self.write([], 1000)
        self.assertEqual(n.handle(self.path, now=1001), "There are no headlines right now.")

    def test_items_and_the_prompt(self):
        self.write([{"title": "Story one.", "source": "Nature", "desc": "More  about it\nhere."}, {"title": "", "source": "x"}], 1000)
        got = n.items(self.path)
        self.assertEqual(got, [{"title": "Story one.", "source": "Nature", "desc": "More about it here."}])
        msgs = n.brief_messages(got)
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertIn("- Story one. More about it here.", msgs[1]["content"])
        self.assertEqual(n.items(self.path + ".missing"), [])

    def test_the_real_file(self):
        if os.path.exists(n.PATH):
            self.assertTrue(n.handle().startswith(("Here are the top headlines", "The headlines may be old")))


if __name__ == "__main__":
    unittest.main()
