"""Tests for echo_names. Run: python3 test_echo_names.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_names as N  # noqa: E402


class Find(unittest.TestCase):
    def test_whole_words_only(self):
        for want, names in (("tea", ["Steak"]), ("ice", ["rice"]), ("egg", ["eggplant"]), ("ham", ["Graham crackers"]),
                            ("rice", ["ice"]), ("1", ["Timer 10"])):
            self.assertIsNone(N.find(want, names, cutoff=0.6), (want, names))

    def test_the_better_match_wins_over_the_earlier_one(self):
        self.assertEqual(N.find("salt", ["unsalted butter", "kosher salt"]), 1)
        self.assertEqual(N.find("oil", ["olive oil", "oil"]), 1)
        self.assertEqual(N.find("almond milk", ["milk", "sweet almond milk"]), 1)

    def test_singular_and_plural(self):
        self.assertEqual(N.find("egg", ["Large eggs"]), 0)
        self.assertEqual(N.find("eggs", ["Egg"]), 0)
        self.assertEqual(N.find("tomato", ["ripe tomatoes"]), 0)

    def test_more_words_than_the_name(self):
        self.assertEqual(N.find("organic milk", ["Milk"]), 0)
        self.assertIsNone(N.find("egg noodles", ["egg"], inner=4))

    def test_misheard(self):
        self.assertEqual(N.find("basta", ["Steak", "Pasta"], cutoff=0.7), 1)
        self.assertIsNone(N.find("basta", ["Steak", "Pasta"]))

    def test_nothing(self):
        self.assertIsNone(N.find("", ["Milk"], cutoff=0.1))
        self.assertIsNone(N.find("milk", [], cutoff=0.1))


if __name__ == "__main__":
    unittest.main()
