#!/usr/bin/env python3
"""The parts of the wake word training that need only numpy. With pyopen-wakeword, onnxruntime and WAKE_MODELS=<folder with the two .onnx files>,
also that training sees exactly the numbers the wake word container computes."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np

import features as F
import phrases
import sources as S


class Licences(unittest.TestCase):
    def test_every_source_is_free_for_commercial_use(self):
        found = S.load_sources()
        self.assertGreaterEqual(len(found), 5)
        for s in found:
            self.assertTrue(s["url"].startswith("https://"), s["name"])
            self.assertRegex(s["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(s["by"] and s["page"])

    def test_a_non_commercial_source_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            p.write_text(json.dumps({"sources": [{"name": "x", "licence": "CC BY-NC 4.0"}]}))
            with self.assertRaises(SystemExit):
                S.load_sources(p)


class Clips(unittest.TestCase):
    def test_no_near_miss_contains_the_wake_phrase(self):
        for name, phrase in phrases.PHRASES.items():
            words = phrase.text.lower().split()[-1] if name != "hey_jarvis" else "hey jarvis"       # "jarvis" without the "hey" is a near miss, on purpose
            self.assertFalse([p for p in phrase.near + phrase.unseen + phrases.SPEECH if f" {words} " in f" {p.lower()} "], name)

    def test_the_test_only_phrases_are_not_learned(self):
        for name, phrase in phrases.PHRASES.items():
            self.assertFalse(set(phrase.unseen) & set(phrase.near + phrases.SPEECH), name)

    def test_the_openings(self):
        for name, phrase in phrases.PHRASES.items():
            said = [text for text, _ in phrase.openings]
            self.assertEqual(len(set(said)), len(said), name)
            self.assertTrue(all(weight > 0 for _, weight in phrase.openings), name)
            self.assertLessEqual(phrase.takes[1], len(set(phrase.near)), name)
        learned = {text for text, _ in phrases.PHRASES["nocti"].openings}
        self.assertEqual({o.lower() for o in phrases.TEST_OPENINGS} - learned, {"oh", "wake up"})       # two that training never has

    def test_every_phrase_can_be_spoken(self):
        for name, phrase in phrases.PHRASES.items():
            self.assertTrue(phrase.ipa and all(weight > 0 for _, weight in phrase.ipa), name)
            self.assertGreaterEqual(len(set(phrase.near)), 60, name)
            self.assertLess(phrase.seconds[0], phrase.seconds[1])

    def test_the_phrase_ends_where_the_label_says(self):
        out = F.place(np.ones(8000), np.full(99999, 2.0), np.full(99999, 3.0), 30, 30000)
        self.assertEqual(len(out), 30 * F.HOP + F.MEL_IN - F.HOP)
        self.assertEqual((out[21999], out[22000], out[29999], out[30000], out[-1]), (2, 1, 1, 3, 3))

    def test_a_phrase_longer_than_the_room_before_it(self):
        out = F.place(np.arange(1, 11, dtype=float), None, None, 1, 4)
        self.assertEqual(list(out[:5]), [7, 8, 9, 10, 0])

    def test_embedding_times(self):
        self.assertEqual(int(F.embedding_end(0)), 10 * 1280 - 160)
        self.assertEqual(int(F.embedding_end(5) - F.embedding_end(4)), F.HOP)


@unittest.skipUnless(os.environ.get("WAKE_MODELS"), "set WAKE_MODELS to compare with the container's own library")
class SameNumbers(unittest.TestCase):
    def test_training_sees_what_the_container_computes(self):
        from pyopen_wakeword import OpenWakeWordFeatures
        rng = np.random.default_rng(0)
        pcm = (rng.normal(size=F.RATE * 6) * (1 + np.sin(np.arange(F.RATE * 6) / 5000)) * 2000).astype(np.int16)
        theirs = OpenWakeWordFeatures.from_builtin()
        live = np.concatenate([e[0, 0] for i in range(0, len(pcm), F.HOP) for e in theirs.process_streaming(pcm[i:i + F.HOP].tobytes())])
        ours = F.Embedder(os.environ["WAKE_MODELS"])(np.concatenate([np.zeros((F.WARM + F.WINDOWS) * F.HOP, np.int16), pcm]))
        self.assertLess(np.abs(live[-len(ours):] - ours).max(), 0.01)


if __name__ == "__main__":
    unittest.main()
