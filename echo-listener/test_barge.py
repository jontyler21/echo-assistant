#!/usr/bin/env python3
"""Tests for echo_barge and the listener's interrupt handling. Run: python3 -I test_barge.py"""
import asyncio
import os
import sys
import time
import unittest
import wave
import io
from unittest import mock

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_barge as b  # noqa: E402
import echo_listener as L  # noqa: E402


class Helpers(unittest.TestCase):
    def test_silence_wav(self):
        w = wave.open(io.BytesIO(b.silence_wav(0.1)))
        self.assertEqual((w.getnchannels(), w.getframerate(), w.getnframes()), (1, 16000, 1600))
        self.assertEqual(L.wav_seconds(b.silence_wav(0.1)), 0.1)

    def test_ready(self):
        self.assertTrue(b.ready(10, 12, False, False))
        self.assertFalse(b.ready(13, 12, False, False))      # not speaking
        self.assertFalse(b.ready(10, 12, True, False))       # an intercom clip
        self.assertFalse(b.ready(10, 12, False, True))       # a command is being heard
        self.assertFalse(b.ready(10, 12, False, False, on=False))


class VS:
    state = "speaking"

    def set(self, state, **kw):
        self.state = state


def listener():
    li = L.Listener.__new__(L.Listener)
    li.vs, li.lat = VS(), {}
    li.timers = li.reminders = li.art = None
    li.in_capture, li.in_followup, li.tap_at, li.tap_evt = False, False, None, asyncio.Event()
    li.say_gen, li.mute_until, li.barged = 0, 0.0, False
    li.stopped = []
    return li


class Interrupt(unittest.IsolatedAsyncioTestCase):
    async def test_a_tap_while_speaking_cuts_the_reply(self):
        li = listener()
        li.mute_until = time.monotonic() + 5
        with mock.patch.object(L, "stop_playback", lambda: li.stopped.append(1)):
            self.assertTrue(li.on_tap())
            await asyncio.sleep(0.05)
        self.assertEqual((li.say_gen, li.mute_until, li.barged, bool(li.tap_evt.is_set())), (1, 0.0, True, True))
        self.assertEqual(li.stopped, [1])

    async def test_a_tap_when_quiet_is_the_same_as_before(self):
        li = listener()
        with mock.patch.object(L, "stop_playback", lambda: li.stopped.append(1)):
            self.assertTrue(li.on_tap())
        self.assertEqual((li.say_gen, li.barged, li.stopped), (0, False, []))

    async def test_do_barge_stops_speech_and_starts_a_tap_session(self):
        li = listener()
        li.mute_until = time.monotonic() + 5
        with mock.patch.object(L, "stop_playback", lambda: li.stopped.append(1)):
            li.do_barge()
            await asyncio.sleep(0.05)
        self.assertEqual((li.say_gen, li.mute_until, li.barged, li.tap_evt.is_set()), (1, 0.0, True, True))
        self.assertIsNotNone(li.tap_at)
        self.assertEqual(li.stopped, [1])


class EndOfCommand(unittest.TestCase):
    """What the wake word paused is given back when the last command is over, not when a reply is cut."""

    def ends(self, barged, tap_at):
        li, duck = listener(), mock.Mock()
        li.barged, li.tap_at, li.tv_hush, li.timers, li.reminders = barged, tap_at, mock.Mock(), mock.Mock(), None
        with mock.patch.object(L.media_duck, "default", lambda: duck):
            li.command_over("what time is it", "serial")
        return ([c[0] for c in duck.method_calls], [c[0] for c in li.tv_hush.method_calls],
                [c[0] for c in li.timers.method_calls], li.vs.state)

    def test_a_reply_that_ended(self):
        self.assertEqual(self.ends(False, None), (["on_done"], ["on_done"], ["release"], "idle"))

    def test_a_reply_that_was_cut(self):
        self.assertEqual(self.ends(True, time.monotonic()), (["on_hold"], ["on_hold"], [], "speaking"))

    def test_a_cut_reply_whose_tap_was_already_served(self):
        self.assertEqual(self.ends(True, None), (["on_done"], ["on_done"], ["release"], "idle"))


class PlayStarted(unittest.TestCase):
    """The Echo's audio log has no year: on New Year's Day the lines of the day before are from last year."""

    def at(self, now, line):
        log = f"UID 10099\n{now}\n{line} player piid:7 state:started\n"
        with mock.patch.object(L, "_adb_run", lambda *a, **k: log), mock.patch.object(L, "_wp_pid", ["123"]), \
                mock.patch.object(L.time, "sleep", lambda s: None):
            t0 = time.monotonic()
            got = L.echo_play_started(t0 - 1, timeout=0)
            return None if got is None else round(got - t0)

    def test_same_day(self):
        self.assertEqual(self.at("12-25 10:00:01.000000000", "12-25 10:00:01:000"), 0)

    def test_new_year(self):
        self.assertIsNone(self.at("01-01 10:00:01.000000000", "12-31 22:00:00:000"))
        self.assertEqual(self.at("01-01 00:00:00.200000000", "12-31 23:59:59:900"), 0)


def services_up():
    import socket
    for port in (10400, 10300):
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
        except OSError:
            return False
    return True


@unittest.skipUnless(services_up(), "wake word and speech-to-text services are not running")
class RealServices(unittest.IsolatedAsyncioTestCase):
    """The real openWakeWord and speech-to-text gate, fed synthesized speech through the barge-in queue."""

    async def pcm_for(self, text):
        import tempfile
        wav = await L.synthesize(text)
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(wav)
            f.flush()
            return L.load_wav_16k(f.name)

    async def run_session(self, pcm):
        li = listener()
        li.args = mock.Mock(wake="hey_jarvis")
        li.bq = asyncio.Queue(maxsize=echo_barge_queue())
        li.mute_until = time.monotonic() + 60
        li.barges = []
        li.do_barge = lambda: li.barges.append(1)
        pcm = bytes(2 * 16000) + pcm + bytes(2 * 16000)        # a second of quiet either side

        async def feed():
            for i in range(0, len(pcm), L.CHUNK_BYTES):
                chunk = pcm[i:i + L.CHUNK_BYTES].ljust(L.CHUNK_BYTES, b"\0")
                await li.bq.put((time.monotonic(), chunk))
                await asyncio.sleep(0.02)
            await asyncio.sleep(1.5)
            li.mute_until = 0.0                                  # the reply ends
        feeder = asyncio.ensure_future(feed())
        try:
            await asyncio.wait_for(li.barge_session(), 40)
        finally:
            feeder.cancel()
        return li.barges

    async def test_the_wake_word_during_a_reply_interrupts(self):
        got = await self.run_session(await self.pcm_for("Hey Jarvis."))
        self.assertEqual(got, [1])

    async def test_other_speech_during_a_reply_does_not(self):
        got = await self.run_session(await self.pcm_for("The weather today is sunny with a high of seventy degrees."))
        self.assertEqual(got, [])


def echo_barge_queue():
    return b.QUEUE_CHUNKS


if __name__ == "__main__":
    unittest.main()
