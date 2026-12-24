"""Offline tests for per-sentence TTS streaming: sentence splitting, part planning, the
order parts are synthesized and published in, cancel, one-sentence passthrough and the kill switch.
No network, no Echo: TTS, the WAV publish and the Echo audio-log probe are stubs.
Run: python3 -I test_tts_stream.py"""
import array
import asyncio
import os
import sys
import time
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402

LONG4 = ("The Eiffel Tower is about 330 metres tall, including its antennas. It was built for the 1889 "
         "World's Fair in Paris. At first many artists called it an eyesore, but it soon became the city's "
         "symbol. Today it draws close to seven million visitors a year.")


def loud_wav(secs):
    """A WAV with no leading/trailing silence (so wav_edges is 0) of this length."""
    n = int(24000 * secs)
    return L.make_wav(array.array("h", [3000]) .tobytes() * n, 24000)


class Split(unittest.TestCase):
    def test_four_sentences(self):
        s = L.split_sentences(LONG4)
        self.assertEqual(len(s), 4)
        self.assertTrue(s[0].endswith("antennas."))
        self.assertEqual(" ".join(s), LONG4)

    def test_abbreviations_and_initials(self):
        t = "Dr. Smith met Mr. Jones at St. Paul's church today. The U.S. Army agrees with J. R. R. Tolkien on this."
        s = L.split_sentences(t)
        self.assertEqual(s, ["Dr. Smith met Mr. Jones at St. Paul's church today.",
                             "The U.S. Army agrees with J. R. R. Tolkien on this."])

    def test_decimals_and_urls(self):
        t = "Pi is about 3.14159 and e is 2.718 roughly. See docs.python.org/3/library for the full details here."
        s = L.split_sentences(t)
        self.assertEqual(len(s), 2)
        self.assertIn("3.14159", s[0])
        self.assertTrue(s[1].startswith("See docs.python.org/3/library"))

    def test_eg_and_pm(self):
        t = "Bring snacks, e.g. Apples or pears, for the trip. We leave at 5 p.m. On Monday we come back home."
        s = L.split_sentences(t)
        self.assertEqual(s, ["Bring snacks, e.g. Apples or pears, for the trip.",
                             "We leave at 5 p.m. On Monday we come back home."])

    def test_short_fragments_merged(self):
        s = L.split_sentences("Yes. Sure. The light in the kitchen is now on. Ok.")
        self.assertEqual(s, ["Yes. Sure. The light in the kitchen is now on. Ok."])
        s = L.split_sentences("Yes. The light in the kitchen is now on and dimmed. The fan stays off for now.")
        self.assertEqual(s, ["Yes. The light in the kitchen is now on and dimmed.", "The fan stays off for now."])

    def test_question_and_exclaim_and_quotes(self):
        s = L.split_sentences('Did you know that cats sleep a lot? "They really do," said the vet! It is true for most.')
        self.assertEqual(len(s), 3)
        self.assertTrue(s[1].startswith('"They'))


class Plan(unittest.TestCase):
    def test_one_sentence_passthrough(self):
        for t in ("Done.", "Turned on the light.", "Sorry, the Claude bridge did not answer."):
            self.assertEqual(L.plan_parts(t), [t])

    def test_long_single_sentence_uses_old_clause_split(self):
        t = "It is twelve degrees outside right now, and it will rain later this evening after six"
        self.assertEqual(L.plan_parts(t), list(L.split_first(t)))

    def test_grow_groups_and_keeps_text(self):
        parts = L.plan_parts(LONG4, grow=3)
        self.assertEqual(parts[0], L.split_sentences(LONG4)[0])
        self.assertEqual(" ".join(parts), LONG4)
        for a, b in zip(parts, parts[1:]):   # each later part fits in grow x the one before (or is one sentence)
            self.assertTrue(len(b) <= 3 * len(a) or b in L.split_sentences(LONG4))
        self.assertEqual(L.plan_parts(LONG4, grow=1), L.split_sentences(LONG4))

    def test_long_reply_more_parts(self):
        t = "Short first one here, okay. " + " ".join(f"Sentence number {i} is a fairly ordinary sentence." for i in range(8))
        parts = L.plan_parts(t, grow=3)
        self.assertGreater(len(parts), 2)
        self.assertEqual(" ".join(parts), t)


class Stream(unittest.TestCase):
    def setUp(self):
        self.saved = (L.play_wav, L.echo_play_started, L.PLAY_START_GUESS, L.SEAM_START_GUESS,
                      L.TTS_STREAM, L.STREAM_GROW)
        self.pubs = []
        L.play_wav = lambda wav: (self.pubs.append((time.monotonic(), wav)), L.wav_seconds(wav))[1]
        L.echo_play_started = lambda t, timeout=1.6: None
        L.PLAY_START_GUESS = 0.0
        L.SEAM_START_GUESS = 0.0
        L.STREAM_GROW = 1.0          # strictly one sentence per part
        L.TTS_STREAM = True

    def tearDown(self):
        (L.play_wav, L.echo_play_started, L.PLAY_START_GUESS, L.SEAM_START_GUESS,
         L.TTS_STREAM, L.STREAM_GROW) = self.saved

    def lis(self, delays=None, fail=None):
        x = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        x.vs.set = lambda *a, **k: None
        self.tts_calls, self.tts_done, self.wavs = [], [], {}
        delays = delays or {}

        async def tts(speech, cache=True):
            self.tts_calls.append(speech)
            await asyncio.sleep(delays.get(len(self.tts_calls), 0.01))
            if fail and fail == len(self.tts_calls):
                raise RuntimeError("kokoro down")
            wav = loud_wav(0.15 + 0.001 * len(self.wavs))   # distinct per part
            self.wavs[speech] = wav
            self.tts_done.append(time.monotonic())
            return wav, speech == "Done."
        x.tts = tts
        return x

    def order(self):
        inv = {w: t for t, w in self.wavs.items()}
        return [inv[w] for _, w in self.pubs]

    def test_ordering_and_first_audio_early(self):
        x = self.lis(delays={1: 0.02, 2: 0.3, 3: 0.3, 4: 0.3})
        asyncio.run(x.say(LONG4, cache=False))
        parts = L.plan_parts(LONG4)
        self.assertEqual(len(parts), 4)
        self.assertEqual(self.tts_calls, parts)
        self.assertEqual(self.order(), parts)
        self.assertLess(self.pubs[0][0], self.tts_done[1])     # part 1 played before part 2 was even ready
        self.assertEqual(x.lat["parts"], 4)
        for (t0, w0), (t1, _) in zip(self.pubs, self.pubs[1:]):   # never published over the part before
            self.assertGreaterEqual(t1 - t0, L.wav_seconds(w0) - 0.01)

    def test_one_sentence_passthrough(self):
        x = self.lis()
        asyncio.run(x.say("Done."))
        self.assertEqual(self.tts_calls, ["Done."])
        self.assertEqual(len(self.pubs), 1)
        self.assertTrue(x.lat["tts_cached"])
        self.assertEqual(x.lat["parts"], 1)

    def test_stop_speaking_cancels_rest(self):
        x = self.lis()

        async def go():
            t = asyncio.ensure_future(x.say(LONG4, cache=False))
            while not self.pubs:
                await asyncio.sleep(0.005)
            x.stop_speaking()
            await t
        asyncio.run(go())
        self.assertEqual(len(self.pubs), 1)

    def test_new_reply_replaces_old(self):
        x = self.lis()

        async def go():
            a = asyncio.ensure_future(x.say(LONG4, cache=False))
            while not self.pubs:
                await asyncio.sleep(0.005)
            await x.say("Done.")
            await a
        asyncio.run(go())
        texts = self.order()
        self.assertEqual(texts, [L.plan_parts(LONG4)[0], "Done."])

    def test_task_cancel_stops_synthesis(self):
        x = self.lis(delays={2: 5.0})

        async def go():
            t = asyncio.ensure_future(x.say(LONG4, cache=False))
            while not self.pubs:
                await asyncio.sleep(0.005)
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertEqual(len(self.pubs), 1)
        self.assertEqual(len(self.tts_calls), 2)    # part 2 was started, part 3 never

    def test_part_failure_keeps_earlier_parts(self):
        x = self.lis(fail=3)
        asyncio.run(x.say(LONG4, cache=False))
        self.assertEqual(len(self.pubs), 2)

    def test_kill_switch_old_two_parts(self):
        L.TTS_STREAM = False
        x = self.lis()
        asyncio.run(x.say(LONG4, cache=False))
        self.assertEqual(self.tts_calls, list(L.split_first(LONG4)))
        self.assertEqual(len(self.pubs), 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
