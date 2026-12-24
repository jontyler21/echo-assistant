"""Offline tests for the ack-window rescue and the ack skip in echo_listener.capture().
No network, no Echo: the speech model is a stub that answers by what it is sent.
Run: python3 -I test_capture_window.py"""
import array
import asyncio
import math
import os
import sys
import time
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_CHIME"] = "1"
os.environ["ECHO_ACK_TEXT"] = "Yes?"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402

CH = L.CHUNK


def chunk(level):
    """One 80 ms chunk with RMS ~level (a 440 Hz tone; 0 = near silence)."""
    a = array.array("h", (int(level * math.sqrt(2) * math.sin(2 * math.pi * 440 * i / L.RATE)) for i in range(CH)))
    return a.tobytes()


QUIET, LOUD = 100, 3000


class FakeStream:
    final = ""

    def __init__(self):
        self.sent, self.buf = 0, []

    async def open(self):
        pass

    async def send(self, c):
        self.sent += len(c)
        self.buf.append(c)

    async def finish(self):
        return FakeStream.final

    def close(self):
        pass


class CaptureWindow(unittest.TestCase):
    def setUp(self):
        self.saved = (L.WhisperStream, L.transcribe, L.media_duck.default, L.log)
        L.WhisperStream = FakeStream
        self.window_text = ""
        self.window_calls = 0

        async def transcribe(pcm):
            self.window_calls += 1
            return self.window_text if self.window_calls == 1 else FakeStream.final
        L.transcribe = transcribe
        L.media_duck.default = lambda *a, **k: type("D", (), {"api_paused": None, "_wake_thread": None})()
        self.logs = []
        L.log = self.logs.append

    def tearDown(self):
        L.WhisperStream, L.transcribe, L.media_duck.default, L.log = self.saved

    def run_capture(self, ring_levels, levels):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lis.vs.level = lambda *a, **k: None
        lis.chime_url, lis.chime_len = "stub://chime", 0.53
        lis.floor.extend([QUIET] * 40)
        base = time.monotonic()
        lis.t_wake = base
        lis.wake_ring = [(base - (len(ring_levels) - i - 1) * L.CHUNK_S, chunk(v)) for i, v in enumerate(ring_levels)]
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
                return await asyncio.wait_for(lis.capture(q), 20)
            finally:
                f.cancel()
        return lis, asyncio.run(go())

    def test_word_inside_window_is_kept(self):
        # "pause" at +0.08..+0.4 s, then quiet: the old code never counted it (inside the ack window)
        self.window_text = "Jarvis. Pause."
        FakeStream.final = "Jarvis, pause. Yes."
        lis, text = self.run_capture([LOUD, QUIET, QUIET, QUIET, QUIET], [LOUD] * 4 + [QUIET] * 30)
        self.assertEqual(text, "pause.")
        self.assertTrue(any("speech in the window" in m for m in self.logs), self.logs)

    def test_ack_alone_is_not_a_command(self):
        # the window holds only the ack: no command, and nothing is answered
        self.window_text = "Yes."
        FakeStream.final = "Yes."
        lis, text = self.run_capture([LOUD, QUIET, QUIET, QUIET, QUIET], [QUIET] * 4 + [LOUD] * 6 + [QUIET] * 50)
        self.assertIsNone(text)

    def test_quiet_window_needs_no_transcription(self):
        self.window_text = "What time is it?"   # the stub answers the first call; it must be the speculative one
        FakeStream.final = "What time is it?"
        lis, text = self.run_capture([QUIET] * 5, [QUIET] * 20 + [LOUD] * 8 + [QUIET] * 14)   # after the ack-detect span (1.5 s)
        self.assertEqual(text, "What time is it?")
        self.assertEqual(self.window_calls, 1)   # only the speculative transcription, no window one

    def test_ack_only_transcript_is_dropped(self):
        # speech after the window that turns out to be the Echo's own "Yes?" (a late ack)
        self.window_text = ""
        FakeStream.final = "Yes."
        lis, text = self.run_capture([QUIET] * 5, [QUIET] * 16 + [LOUD] * 3 + [QUIET] * 20)
        self.assertIsNone(text)

    def test_ack_skipped_when_talking_through_the_wake(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.floor.extend([QUIET] * 40)
        lis.wake_ring = [(0, chunk(QUIET))] * 4 + [(0, chunk(LOUD))]
        self.assertFalse(lis.ack_wanted())
        lis.wake_ring = [(0, chunk(LOUD))] * 2 + [(0, chunk(QUIET))] * 3
        self.assertTrue(lis.ack_wanted())


class WindowWords(unittest.TestCase):
    def test_cases(self):
        ww = L.window_words
        self.assertEqual(ww("Yes."), "")
        self.assertEqual(ww("Yeah, yes."), "")
        self.assertEqual(ww("Hey, Jarvis. Yes."), "")
        self.assertEqual(ww("Jarvis."), "")
        self.assertEqual(ww("Jarvis. Pause."), "Pause.")
        self.assertEqual(ww("Yes. Open Claude."), "Open Claude.")
        self.assertEqual(ww("Yesterday's weather?"), "Yesterday's weather?")
        self.assertEqual(L._ACK_TAIL.sub("", "Pause. Yes."), "Pause.")
        self.assertEqual(L._ACK_TAIL.sub("", "Is the TV on?"), "Is the TV on?")


if __name__ == "__main__":
    unittest.main()
