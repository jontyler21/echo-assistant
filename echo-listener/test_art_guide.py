#!/usr/bin/env python3
"""Tests for echo_art_guide. Run: python3 test_art_guide.py"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_art_guide as g

ITEMS = [{"f": "001.jpg", "t": "Stacks of Wheat", "a": "Claude Monet", "y": "1890–91"},
         {"f": "002.jpg", "t": "Water Lilies", "a": "Claude Monet", "y": "1906"},
         {"f": "003.jpg", "t": "Seascape", "a": "Pierre-Auguste Renoir", "y": "1879"}]


class Match(unittest.TestCase):
    def test_which(self):
        for t in ("what painting is this", "What is this painting?", "who painted this", "Who painted that?", "what's this painting called",
                  "who is the artist", "when was this painted", "which artist painted this", "what year was this painting made"):
            self.assertEqual(g.match(t), "which", t)

    def test_about(self):
        for t in ("tell me about this painting", "tell me something about this picture", "tell me about the artist",
                  "tell me about this", "what's the story behind this painting", "Hey Jarvis, tell me about this artwork"):
            self.assertEqual(g.match(t), "about", t)

    def test_more(self):
        for t in ("show me more by this artist", "show me more like this", "another one by the same artist", "show me another painting like this",
                  "more by this painter", "give me something like this"):
            self.assertEqual(g.match(t), "more", t)

    def test_other_speech_is_left_alone(self):
        for t in ("what is this", "who painted the house", "tell me about the weather", "what time is it", "show me the news",
                  "what is the weather like", "show me art", "who is the president", "when was the war"):
            self.assertIsNone(g.match(t), t)


class Data(unittest.TestCase):
    def test_title_parsing(self):
        self.assertEqual(g.parse_title("Stacks of Wheat | Claude Monet | 1890–91"), {"t": "Stacks of Wheat", "a": "Claude Monet", "y": "1890–91"})
        self.assertIsNone(g.parse_title("Art"))
        self.assertIsNone(g.parse_title(""))
        self.assertEqual(g.parse_title("A | B")["y"], "")

    def test_replies(self):
        art = g.parse_title("Stacks of Wheat | Claude Monet | 1890–91")
        self.assertEqual(g.which_reply(art), "That's Stacks of Wheat, by Claude Monet, 1890 to 91.")
        self.assertIn('"Stacks of Wheat" by Claude Monet (1890–91)', g.about_prompt(art))
        self.assertEqual(g.index_of(ITEMS, art), 1)

    def test_more_prefers_the_same_artist(self):
        art = {"t": "Stacks of Wheat", "a": "Claude Monet", "y": ""}
        self.assertEqual(g.more(art, ITEMS, random.Random(1)), (2, "Another one by Claude Monet."))
        art = {"t": "Seascape", "a": "Pierre-Auguste Renoir", "y": ""}
        n, reply = g.more(art, ITEMS, random.Random(1))
        self.assertIn(n, (1, 2))
        self.assertIn("only Renoir I have", reply)
        self.assertEqual(g.more({"t": "A", "a": "B"}, [{"t": "A", "a": "B"}])[0], None)

    def test_the_real_list_loads(self):
        items = g.load()
        if items:
            self.assertTrue(all(i.get("t") and i.get("a") for i in items))
        self.assertEqual(g.load("/nonexistent.json"), [])


if __name__ == "__main__":
    unittest.main()
