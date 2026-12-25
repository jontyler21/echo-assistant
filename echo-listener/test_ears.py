#!/usr/bin/env python3
"""Tests for echo_ears. Run: python3 test_ears.py (the last test needs the bark venv and bwrap)."""
import os
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_ears as e

if not e.labels():      # model not downloaded: the class names these tests use are enough
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "yamnet_labels_subset.txt")) as f:
        e._labels.extend(f.read().split("\n"))
LAB = {n: i for i, n in enumerate(e.labels())}
BLOCK = b"\x20\x03" * (e.BLOCK // 2)      # a loud block (rms 800)
QUIET = b"\x01\x00" * (e.BLOCK // 2)


def vec(scores=None):
    v = [0.0] * 521
    for name, s in (scores or {}).items():
        v[LAB[name]] = s
    return v


class Say:
    def __init__(self):
        self.said, self.evt = [], threading.Event()

    def __call__(self, t):
        self.said.append(t)
        self.evt.set()


class Match(unittest.TestCase):
    def test_tell(self):
        for t in ("tell me when the dryer buzzes", "Hey Jarvis, let me know when the popcorn stops popping", "warn me if the smoke alarm goes off",
                  "notify me once the kettle whistles"):
            self.assertEqual(e.match(t)[0], "tell", t)

    def test_learn_forget_cancel_list(self):
        self.assertEqual(e.match("learn this sound, it's the dryer"), ("learn", {"name": "dryer"}))
        self.assertEqual(e.match("Learn this sound. It is my dishwasher"), ("learn", {"name": "dishwasher"}))
        self.assertEqual(e.match("learn the washing machine sound"), ("learn", {"name": "washing machine"}))
        self.assertEqual(e.match("learn this sound"), ("learn", {"name": ""}))
        self.assertEqual(e.match("forget the dryer sound"), ("forget", {"name": "dryer"}))
        self.assertEqual(e.match("stop listening for sounds")[0], "cancel")
        self.assertEqual(e.match("what sounds do you know")[0], "list")

    def test_other_speech_is_left_alone(self):
        for t in ("tell me a joke", "tell me about the weather", "what time is it", "remind me when I get home to call mom",
                  "play some music", "the dryer is done"):
            self.assertEqual(e.match(t), (None, None), t)


class AddedWhileScoring(unittest.TestCase):
    """The voice thread changes the watches while the audio thread goes through them: neither may undo the other."""

    def ears(self, during):
        got = {}

        ears = e.Ears(lambda t: None, scorer=lambda block: vec(), path=os.devnull)
        ears.sounds = {}
        fires = ears._fires

        def slow(*a):                      # a request that arrives while one watch is being looked at
            ears._fires = fires
            t = threading.Thread(target=lambda: got.update(said=during(ears)))
            t.start()
            t.join(0.2)
            got["thread"] = t
            return fires(*a)
        ears._fires = slow
        ears.watchers = [{"kind": "classes", "ids": [0], "mode": "start", "hits": [], "seen": 0, "last": 0.0, "until": ears.clock() + 60, "say": "x"}]
        ears.process(QUIET)
        got["thread"].join(2)
        return ears

    def test_a_new_watch_is_kept(self):
        ears = self.ears(lambda x: x.handle("tell", {"phrase": "tell me when the smoke alarm goes off"}))
        self.assertEqual(len(ears.watchers), 2)

    def test_a_cancel_is_kept(self):
        ears = self.ears(lambda x: x.handle("cancel", {}))
        self.assertEqual(ears.watchers, [])


class Watches(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.say, self.t = Say(), [0.0]
        self.scores = []
        self.ears = e.Ears(self.say, scorer=lambda b: self.scores.pop(0) if self.scores else vec(), floor=lambda: 60.0,
                           path=os.path.join(t.name, "sounds.json"), clock=lambda: self.t[0])

    def run_blocks(self, items, step=1.0):
        for v, b in items:
            self.scores.append(v)
            self.t[0] += step
            self.ears.process(b)

    def test_beep_needs_two_hits_or_one_sure_one(self):
        self.assertIn("beep from the dryer", self.ears.handle("tell", {"phrase": "the dryer is done"}))
        self.run_blocks([(vec({"Beep, bleep": 0.6}), BLOCK), (vec(), BLOCK)])
        self.assertEqual(self.say.said, [])
        self.run_blocks([(vec({"Beep, bleep": 0.6}), BLOCK)])
        self.assertEqual(self.say.said, ["I heard a beep. Your dryer may be done."])
        self.assertFalse(self.ears.active())                         # one-shot
        self.ears.handle("tell", {"phrase": "the oven timer beeps"})
        self.run_blocks([(vec({"Buzzer": 0.9}), BLOCK)])
        self.assertEqual(len(self.say.said), 2)

    def test_hits_too_far_apart_do_not_count(self):
        self.ears.handle("tell", {"phrase": "the microwave beeps"})
        self.run_blocks([(vec({"Beep, bleep": 0.6}), BLOCK)])
        self.t[0] += e.SPAN_S + 1
        self.run_blocks([(vec({"Beep, bleep": 0.6}), BLOCK)])
        self.assertEqual(self.say.said, [])

    def test_quiet_room_never_fires(self):
        self.ears.handle("tell", {"phrase": "the smoke alarm goes off"})
        self.run_blocks([(vec({"Smoke detector, smoke alarm": 0.95}), QUIET)] * 3)
        self.assertEqual(self.say.said, [])

    def test_popcorn_stop(self):
        self.assertIn("popping stops", self.ears.handle("tell", {"phrase": "the popcorn stops popping"}))
        pops = [(vec({"Crackle": 0.7}), BLOCK)] * 4
        self.run_blocks(pops + [(vec(), BLOCK)] * (e.STOP_QUIET - 1))
        self.assertEqual(self.say.said, [])
        self.run_blocks([(vec(), BLOCK)])
        self.assertEqual(self.say.said, ["The popping has stopped. The popcorn should be done."])

    def test_popcorn_start_when_you_do_not_say_stop(self):
        self.ears.handle("tell", {"phrase": "the popcorn pops"})
        self.run_blocks([(vec({"Crackle": 0.9}), BLOCK)])
        self.assertEqual(self.say.said, ["I hear popping."])

    def test_watch_expires_quietly_and_cancel(self):
        self.ears.handle("tell", {"phrase": "the doorbell rings"})
        self.t[0] += e.EXPIRE_S + 1
        self.run_blocks([(vec({"Doorbell": 0.9}), BLOCK)])
        self.assertEqual((self.say.said, self.ears.active()), ([], False))
        self.ears.handle("tell", {"phrase": "the doorbell rings"})
        self.assertIn("stopped listening", self.ears.handle("cancel", {}))
        self.assertFalse(self.ears.active())

    def test_unknown_sound_says_how_to_teach(self):
        self.assertIn("learn this sound", self.ears.handle("tell", {"phrase": "you hear the neighbour sneeze"}))
        self.assertFalse(self.ears.active())

    def test_a_phrase_that_is_not_about_sound_is_left_to_the_other_routes(self):
        for phrase in ("it is going to rain", "the game starts", "it is five o'clock"):
            self.assertIsNone(self.ears.handle("tell", {"phrase": phrase}), phrase)

    def test_feed_does_nothing_unless_something_is_open(self):
        self.ears.feed(BLOCK * 3)
        self.assertEqual((len(self.ears.buf), self.ears.thread), (0, None))

    def test_feed_scores_on_its_thread_and_speaks(self):
        self.ears.handle("tell", {"phrase": "the smoke alarm"})
        self.scores[:] = [vec({"Fire alarm": 0.9})]
        self.ears.feed(BLOCK)
        self.assertTrue(self.say.evt.wait(3))
        self.assertEqual(self.say.said, ["I hear the smoke alarm."])


class Lessons(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = os.path.join(t.name, "sounds.json")
        self.say, self.scores = Say(), []
        self.ears = e.Ears(self.say, scorer=lambda b: self.scores.pop(0), floor=lambda: 60.0, path=self.path)

    def lesson(self, vectors, block=BLOCK):
        self.assertIn("Make the dryer sound now", self.ears.handle("learn", {"name": "dryer"}))
        for v in vectors:
            self.scores.append(v)
            self.ears.process(block)

    def test_learns_and_then_recognises(self):
        dryer = vec({"Buzzer": 0.7, "Beep, bleep": 0.3})
        self.lesson([dryer] * 8 + [vec()] * 4)
        self.assertEqual(self.say.said, ["Got it. I will know the dryer."])
        self.assertIn("dryer", e.load_sounds(self.path))                    # saved, scores only
        e2 = e.Ears(self.say, scorer=lambda b: self.scores.pop(0), floor=lambda: 60.0, path=self.path)
        self.assertIn("I'll tell you when I hear the dryer", e2.handle("tell", {"phrase": "the dryer is done"}))
        self.scores[:] = [vec({"Buzzer": 0.65, "Beep, bleep": 0.35}), vec({"Buzzer": 0.7})]
        e2.process(BLOCK)
        e2.process(BLOCK)
        self.assertEqual(self.say.said[-1], "I heard the dryer.")

    def test_a_different_sound_does_not_match(self):
        self.lesson([vec({"Buzzer": 0.7})] * 12)
        e2 = e.Ears(self.say, scorer=lambda b: self.scores.pop(0), floor=lambda: 60.0, path=self.path)
        e2.handle("tell", {"phrase": "the dryer"})
        self.scores[:] = [vec({"Doorbell": 0.9})] * 3
        for _ in range(3):
            e2.process(BLOCK)
        self.assertEqual(self.say.said, ["Got it. I will know the dryer."])

    def test_speech_and_quiet_are_not_learned(self):
        self.lesson([vec({"Speech": 0.9, "Buzzer": 0.7})] * 12)
        self.assertIn("did not hear a clear sound", self.say.said[-1])
        self.assertEqual(e.load_sounds(self.path), {})
        self.lesson([vec({"Buzzer": 0.7})] * 12, block=QUIET)
        self.assertIn("did not hear a clear sound", self.say.said[-1])

    def test_unsteady_sound_is_refused(self):
        self.lesson([vec({"Buzzer": 0.9}), vec({"Doorbell": 0.9}), vec({"Knock": 0.9}), vec({"Whistle": 0.9})] * 3)
        self.assertIn("not steady", self.say.said[-1])

    def test_forget_and_list(self):
        self.lesson([vec({"Buzzer": 0.7})] * 12)
        self.assertEqual(self.ears.handle("list", {}), "I know dryer.")
        self.assertIn("forgot the dryer", self.ears.handle("forget", {"name": "dryer"}))
        self.assertEqual(e.load_sounds(self.path), {})
        self.assertIn("do not know a dryer", self.ears.handle("forget", {"name": "dryer"}))
        self.assertIn("what it is", self.ears.handle("learn", {"name": ""}))


@unittest.skipUnless(os.path.exists(e.echo_bark.PYTHON) and os.path.exists(e.MODEL), "bark venv not installed")
class RealModel(unittest.TestCase):
    def test_synthetic_beeps_score_as_a_beep(self):
        import math
        s = e.AllScorer()
        self.addCleanup(s.close)
        n = e.BLOCK // 2
        pcm = b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 2700 * i / 16000)) if (i / 16000) % 0.4 < 0.2 else 0) for i in range(n))
        v = s(pcm)
        self.assertEqual(len(v), 521)
        self.assertGreater(max(v[i] for i in e.class_ids(["Beep, bleep"])), e.THRESH)


if __name__ == "__main__":
    unittest.main()
