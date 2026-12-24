"""Offline tests for the cut-off-command fixes: dangling_tail(), bare_play() and the "What should I play?" flow in
Listener.handle(). No Echo, no audio, no network: say() and the routing are stubs.
Run: python3 -I test_dangle.py"""
import array
import asyncio
import math
import os
import sys
import time
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402

QUIET, LOUD = 100, 3000


def chunk(level):
    a = array.array("h", (int(level * math.sqrt(2) * math.sin(2 * math.pi * 440 * i / L.RATE)) for i in range(L.CHUNK)))
    return a.tobytes()


class FakeStream:
    """Whisper stub: what it hears depends on how much audio was sent (a short send is the cut-off sentence)."""
    def __init__(self):
        self.sent, self.buf = 0, []

    async def open(self):
        pass

    async def send(self, c):
        self.sent += len(c)
        self.buf.append(c)

    async def finish(self):
        return heard(self.sent)

    def close(self):
        pass


FINISHED = []      # set by a test: whisper always hears a finished sentence


def heard(nbytes):
    if FINISHED:
        return FINISHED[0]
    return "Can you play some jazz" if nbytes > 20 * L.CHUNK * 2 else "Can you play some"


class Stop(Exception):
    pass


class Tail(unittest.TestCase):
    def test_cut_off_commands_wait(self):
        for t in ("Can you play some", "can you play some.", "Play", "turn the", "what's the", "put the lights in", "Play a"):
            self.assertTrue(L.dangling_tail(t), t)

    def test_finished_commands_do_not_wait(self):
        for t in ("Can you play some jazz", "play the beatles", "turn off the light", "play jazz please", "go home", "what is this", "", "   "):
            self.assertFalse(L.dangling_tail(t), t)

    def test_switch_off(self):
        self.assertGreater(L.DANGLE_S, L.VAD_SILENCE)


class Bare(unittest.TestCase):
    def test_bare_play(self):
        for t in ("Can you play some", "play some", "Play.", "Could you please play a", "hey jarvis, can you play something", "put on some"):
            self.assertTrue(L.bare_play(t), t)

    def test_real_requests_are_not_bare(self):
        for t in ("play some jazz", "can you play some music", "play the beatles", "play it again", "pause", "what should I play"):
            self.assertFalse(L.bare_play(t), t)


class Capture(unittest.TestCase):
    """The real Listener.capture(): speech, a 1.2 s pause on "some", then the rest."""
    def setUp(self):
        self.saved = (L.WhisperStream, L.transcribe, L.media_duck.default, L.log, L.DANGLE_S)
        L.WhisperStream = FakeStream

        async def transcribe(pcm):
            return heard(len(pcm))
        L.transcribe = transcribe
        L.media_duck.default = lambda *a, **k: type("D", (), {"api_paused": None, "_wake_thread": None})()
        self.logs = []
        L.log = self.logs.append

    def tearDown(self):
        L.WhisperStream, L.transcribe, L.media_duck.default, L.log, L.DANGLE_S = self.saved

    def run_capture(self, levels):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lis.vs.level = lambda *a, **k: None
        lis.chime_url, lis.chime_len = "stub://chime", 0.53
        lis.floor.extend([QUIET] * 40)
        base = time.monotonic()
        lis.t_wake = base
        lis.wake_ring = [(base - (4 - i) * L.CHUNK_S, chunk(QUIET)) for i in range(5)]
        lis.ack_skipped = not lis.ack_wanted()

        async def go():
            q = asyncio.Queue()

            async def feed():
                for k, v in enumerate(levels):
                    t = base + (k + 1) * L.CHUNK_S
                    await asyncio.sleep(max(0.0, t - time.monotonic()))
                    await q.put((t, chunk(v)))
                await q.put(None)
            f = asyncio.ensure_future(feed())
            try:
                return await asyncio.wait_for(lis.capture(q), 25)
            finally:
                f.cancel()
        return asyncio.run(go())

    PAUSE = [QUIET] * 20 + [LOUD] * 8 + [QUIET] * 15 + [LOUD] * 8 + [QUIET] * 40

    def test_pause_on_some_keeps_the_rest(self):
        L.DANGLE_S = 2.0
        self.assertEqual(self.run_capture(self.PAUSE), "Can you play some jazz")

    def test_without_the_fix_it_is_cut_off(self):
        L.DANGLE_S = 0
        self.assertEqual(self.run_capture(self.PAUSE), "Can you play some")

    def test_finished_command_is_not_delayed(self):
        L.DANGLE_S = 2.0
        FINISHED[:] = ["Can you play some jazz"]
        self.addCleanup(FINISHED.clear)
        t0 = time.monotonic()
        text = self.run_capture([QUIET] * 20 + [LOUD] * 8 + [QUIET] * 40)
        self.assertEqual(text, "Can you play some jazz")
        self.assertLess(time.monotonic() - t0, 3.6)       # 1.6 s of start wait + 0.64 s of speech + ~0.8 s endpoint; a 2 s wait would be over 4.2


class Flow(unittest.TestCase):
    def make(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lambda *a, **k: None
        lis.said, lis.routed = [], []

        async def say(t, cache=True):
            lis.said.append(t)

        def vt(text):
            lis.routed.append(text)
            raise Stop
        lis.say = say
        lis.followup().voice_toggle = vt
        return lis

    def run_handle(self, lis, text):
        try:
            asyncio.run(lis.handle(text))
        except Stop:
            pass

    def test_asks_then_plays_the_answer(self):
        lis = self.make()
        self.run_handle(lis, "Can you play some")
        self.assertEqual(lis.said, ["What should I play?"])
        self.assertEqual(lis.routed, [])
        self.run_handle(lis, "Some jazz.")
        self.assertEqual(lis.routed, ["play Some jazz"])

    def test_answer_is_used_once(self):
        lis = self.make()
        self.run_handle(lis, "play some")
        self.run_handle(lis, "jazz")
        self.run_handle(lis, "what time is it")
        self.assertEqual(lis.routed, ["play jazz", "what time is it"])

    def test_cancel_and_full_play_pass_through(self):
        lis = self.make()
        self.run_handle(lis, "play some")
        self.run_handle(lis, "never mind")
        self.assertEqual(lis.routed, ["never mind"])
        self.run_handle(lis, "play some")
        self.run_handle(lis, "play the beatles")
        self.assertEqual(lis.routed[-1], "play the beatles")

    def test_old_ask_expires(self):
        lis = self.make()
        self.run_handle(lis, "play some")
        lis.play_ask = 1          # long ago
        self.run_handle(lis, "what time is it")
        self.assertEqual(lis.routed, ["what time is it"])

    def test_off_switch(self):
        old = L.PLAY_ASK
        L.PLAY_ASK = False
        try:
            lis = self.make()
            self.run_handle(lis, "play some")
            self.assertEqual(lis.said, [])
            self.assertEqual(lis.routed, ["play some"])
        finally:
            L.PLAY_ASK = old


if __name__ == "__main__":
    unittest.main()
