"""Wake STT gate (echo_wakegate.py + the listener hooks, 2026-11-29): fuzzy match, fail open, off / shadow / on in
wake_session() and the main loop, and nothing written to disk except the wake log row (no audio, no transcript).
No Echo, no audio played, no real STT: transcribe() is a stub; a fake Wyoming wake server runs on 127.0.0.1.
Run: python3 -I test_wakegate.py"""
import array
import asyncio
import collections
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_wakegate as G  # noqa: E402
import echo_wakelog as W  # noqa: E402
import echo_listener as L  # noqa: E402

SECRET = "zebra quartz marmalade"     # a transcript that must never reach any file


def tone(amp, n=1280):
    return array.array("h", [amp if i % 2 else -amp for i in range(n)]).tobytes()


class AfterThePhrase(unittest.TestCase):
    def test_what_follows_the_wake_phrase(self):
        for text, want in (("Hey Jarvis, cancel all timers.", "cancel all timers."), ("Hey, Jarvis. Pause. Yes.", "Pause. Yes."), ("jarvis what time is it", "what time is it"),
                           ("the train. Hey Jarvis, pause", "pause"), ("Travis is here. Hey Jarvis, pause.", "pause."), ("Hey service, stop", "stop"), ("Hey jar vis, stop.", "stop."),
                           ("Hey Jarvis.", "Hey Jarvis."), ("so I said hey jarvis", "hey jarvis"), ("Hey Jarvis, call room service.", "call room service."),
                           ("Harvest, cancel all timers.", None), ("call room service", None), ("", None), (None, None)):
            self.assertEqual(G.after(text), want, text)


class Match(unittest.TestCase):
    def test_true(self):
        for t in ("hey jarvis", "Hey, Jarvis.", "jarvis", "hey travis", "service", "Jarvas", "jarvus", "Hey Jervis!",
                  "arvis", "harvis", "Jar vis", "JARVIS, what's the time", "hey jarvis's"):
            self.assertTrue(G.matches(t), t)

    def test_false(self):
        for t in ("the weather is nice", "", None, "hey", "and that's why the senate voted on tuesday",
                  "coming up next on channel five news", "travels", "harvest season", "nervous", "davis",
                  "car visit", "it's a pretty garden", "service" [:4]):
            self.assertFalse(G.matches(t), t)

    def test_env_parsing(self):
        self.assertEqual((G._mode("SHADOW"), G._mode("On"), G._mode("bogus"), G._mode(None)),
                         ("shadow", "on", "off", "off"))
        self.assertEqual(G._float("x", 1.6, 0.4, 4.0), 1.6)
        self.assertEqual(G._float("9", 1.6, 0.4, 4.0), 4.0)
        self.assertEqual(G.ring_chunks(0.08, 1.6), 20)
        self.assertEqual(G.MODE, os.environ.get("ECHO_WAKE_STT_GATE", "off") if os.environ.get("ECHO_WAKE_STT_GATE")
                         in G.MODES else "off")


class Check(unittest.TestCase):
    def test_match_and_no_match(self):
        async def stt(pcm):
            return "Hey Jarvis."
        async def tv(pcm):
            return "the weather is nice"
        self.assertEqual(asyncio.run(G.check(b"x", stt))[0], True)
        self.assertEqual(asyncio.run(G.check(b"x", tv))[0], False)

    def test_fail_open_on_timeout(self):
        async def slow(pcm):
            await asyncio.sleep(5)
            return "hey jarvis"
        t0 = time.monotonic()
        match, ms = asyncio.run(G.check(b"x", slow, timeout=0.2))
        self.assertIsNone(match)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertGreaterEqual(ms, 150)

    def test_fail_open_on_error_and_no_audio(self):
        async def boom(pcm):
            raise ConnectionRefusedError("stt down")
        calls = []
        async def never(pcm):
            calls.append(1)
            return "jarvis"
        self.assertIsNone(asyncio.run(G.check(b"x", boom))[0])
        self.assertIsNone(asyncio.run(G.check(b"", never))[0])
        self.assertEqual(calls, [])


class VS:
    def __init__(self):
        self.states = []

    def set(self, state, **kw):
        self.states.append(state)

    def level(self, x):
        pass

    def heartbeat(self):
        pass


class Args:
    wake = "hey_jarvis"
    inject = True
    once = False


def bare_listener():
    li = L.Listener.__new__(L.Listener)
    li.vs, li.lat, li.args = VS(), {}, Args()
    li.floor = collections.deque(maxlen=40)
    li.floor_meds = collections.deque(maxlen=200)
    li._floor_n = 0
    li.wake_ok = False
    li.say_gen = 0
    li.tier_last = None
    li.ack_skipped = False
    li.ack_pending = False
    li.detections = 0
    li.wake_ring = []
    return li


class Base(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self._log, L.log = L.log, self.logs.append
        self.d = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.d.name, "wakes.jsonl")
        self._def, W._default = W._default, W.WakeLog(self.path)
        self._saved = (L.TAP, L.WAKELOG, L.WAKEGATE, L.transcribe, L.FOLLOWUP)
        L.TAP, L.WAKELOG, L.FOLLOWUP = False, True, False
        self.stt_calls = []

    def tearDown(self):
        L.TAP, L.WAKELOG, L.WAKEGATE, L.transcribe, L.FOLLOWUP = self._saved
        L.log, W._default = self._log, self._def
        self.d.cleanup()

    def stub_stt(self, text, delay=0.0, fail=False):
        async def stt(pcm):
            self.stt_calls.append(len(pcm))
            await asyncio.sleep(delay)
            if fail:
                raise ConnectionError("busy")
            return text
        L.transcribe = stt

    def rows(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path) as f:
            return [json.loads(x) for x in f]

    def no_secret_on_disk(self):
        for root, _, files in os.walk(self.d.name):
            for n in files:
                with open(os.path.join(root, n), "rb") as f:
                    data = f.read()
                self.assertNotIn(SECRET.encode(), data)
                self.assertNotIn(tone(3277)[:256], data)       # no audio bytes either
                self.assertFalse(n.endswith((".wav", ".pcm", ".raw")), n)


class WakeSession(Base):
    async def detect(self, li, n_chunks=40, det_at=30):
        async def server(r, w):
            n = 0
            while True:
                try:
                    t, d, _ = await L.wy_recv(r)
                except (ConnectionError, asyncio.IncompleteReadError):
                    return
                if t == "audio-chunk":
                    n += 1
                    if n == det_at:
                        w.write(json.dumps({"type": "detection",
                                            "data": {"name": "hey_jarvis", "timestamp": 2400}}).encode() + b"\n")
                        await w.drain()
        srv = await asyncio.start_server(server, "127.0.0.1", 0)
        wake0, L.WAKE = L.WAKE, ("127.0.0.1", srv.sockets[0].getsockname()[1])
        q = asyncio.Queue()
        for _ in range(n_chunks):
            q.put_nowait((time.monotonic(), tone(3277)))
        try:
            await asyncio.wait_for(li.wake_session(q), 10)
        finally:
            L.WAKE = wake0
            srv.close()

    def test_off_is_a_noop(self):
        L.WAKEGATE = "off"
        self.stub_stt("hey jarvis")
        li = bare_listener()
        asyncio.run(self.detect(li))
        self.assertIsNone(li.gate_pcm)
        self.assertEqual(li.vs.states, ["wake"])
        self.assertEqual(len(li.wake_ring), L.PREROLL_CHUNKS)
        li.write_wake_row(None).join(5)
        r = self.rows()[0]
        self.assertNotIn("gate_match", r)
        self.assertNotIn("gate_ms", r)
        self.assertEqual(self.stt_calls, [])

    def test_ring_holds_1_6_s_preroll_unchanged(self):
        L.WAKEGATE = "shadow"
        li = bare_listener()
        asyncio.run(self.detect(li))
        self.assertEqual(len(li.gate_pcm), 20 * L.CHUNK_BYTES)       # 1.6 s before the wake
        self.assertEqual(len(li.wake_ring), L.PREROLL_CHUNKS)        # capture's pre-roll is as before
        self.assertEqual(li.vs.states, ["wake"])                     # shadow: the flash is instant as before

    def test_the_whole_wake_phrase_is_kept_for_the_command_without_the_gate_too(self):
        for L.WAKEGATE in ("off", "shadow"):
            li = bare_listener()
            asyncio.run(self.detect(li))
            self.assertEqual(len(li.wake_whole), 20)
            self.assertEqual(li.wake_whole[-L.PREROLL_CHUNKS:], li.wake_ring)

    def test_on_defers_the_flash_and_rejects(self):
        L.WAKEGATE = "on"
        self.stub_stt(SECRET)
        li = bare_listener()
        asyncio.run(self.detect(li))
        self.assertEqual(li.vs.states, [])                           # no glow before the gate
        ok = asyncio.run(li.wake_gate_on())
        self.assertFalse(ok)
        self.assertEqual(li.vs.states, [])
        self.assertIsNone(li.gate_pcm)
        self.assertIsNone(li.wake_meta)
        for _ in range(50):
            if self.rows():
                break
            time.sleep(0.05)
        r = self.rows()[0]
        self.assertEqual((r["outcome"], r["gate_match"]), ("gate_reject", False))
        self.assertIsInstance(r["gate_ms"], int)
        self.assertEqual(self.stt_calls, [20 * L.CHUNK_BYTES])
        self.assertFalse(any(SECRET in m for m in self.logs))
        self.no_secret_on_disk()

    def test_on_fails_open(self):
        L.WAKEGATE = "on"
        for kw in ({"text": "x", "fail": True}, {"text": "hey jarvis", "delay": 3.0}):
            self.stub_stt(**kw)
            li = bare_listener()
            asyncio.run(self.detect(li))
            t0 = time.monotonic()
            with unittest.mock.patch.object(G, "TIMEOUT_S", 0.3):
                ok = asyncio.run(li.wake_gate_on())
            self.assertTrue(ok)
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertEqual(li.vs.states, ["wake"])
            self.assertIsNone(li.wake_meta["gate_match"])
            self.assertGreaterEqual(li.t_wake, t0)                    # the ack window starts after the gate

    def test_on_passes_a_match(self):
        L.WAKEGATE = "on"
        self.stub_stt("Hey, Jarvis.")
        li = bare_listener()
        asyncio.run(self.detect(li))
        self.assertTrue(asyncio.run(li.wake_gate_on()))
        self.assertEqual((li.wake_meta["gate_match"], li.vs.states), (True, ["wake"]))

    def test_tap_bypasses_the_gate(self):
        L.WAKEGATE = "on"
        li = bare_listener()
        li.gate_pcm = b"old"
        li._tap_start(0)
        self.assertIsNone(li.gate_pcm)
        self.assertEqual(li.vs.states, ["wake"])


class MainLoop(Base):
    """The real Listener.main() loop with the wake session, capture, ack and ducking stubbed: what happens after a
    wake in each gate mode."""

    def run_main(self, mode, stt_text, stt_delay=0.0):
        L.WAKEGATE = mode
        self.stub_stt(stt_text, delay=stt_delay)
        li = bare_listener()
        ev = []
        li.chime_url, li.chime_len = "http://x/ack.wav", 0.3
        li.onset_watch = None
        li.mute_until = 0.0
        li.timers = li.reminders = li.art = li.cooking = None
        calls = {"n": 0}

        async def wake_session(q):
            calls["n"] += 1
            if calls["n"] > 1:
                raise EOFError
            li.via_tap = False
            li.t_wake = time.monotonic()
            li.lat = {"t_wake": li.t_wake}
            li.wake_meta = li.new_wake_meta("hey_jarvis", 1000, 16000, [tone(3277)])
            li.gate_pcm = tone(3277) * 20
            ev.append(("wake", time.monotonic()))

        async def capture(q):
            ev.append(("capture", time.monotonic()))
            return None

        class Duck:
            def on_wake(self, serial):
                ev.append(("duck", time.monotonic()))

            def on_done(self, text, serial):
                pass
            api_paused = paused = None

        class Mic:
            started, serial = None, None

            async def chunks(self):
                await asyncio.sleep(30)
                if False:
                    yield b""

            def stop(self):
                pass

        li.wake_session, li.capture = wake_session, capture
        li.publish_ack = lambda: ev.append(("ack", time.monotonic()))
        saved = (L.CHIME, L.ECHO_MUSIC, L.media_duck.default, L.TAP)
        L.CHIME, L.ECHO_MUSIC, L.TAP = False, False, False
        L.media_duck.default = lambda: Duck()
        try:
            async def go():
                await asyncio.wait_for(li.main(Mic()), 10)
                await asyncio.sleep(stt_delay + 0.2)          # let a shadow check finish
            asyncio.run(go())
        finally:
            L.CHIME, L.ECHO_MUSIC, L.media_duck.default, L.TAP = saved
        for _ in range(50):
            if self.rows():
                break
            time.sleep(0.05)
        return li, ev

    def test_shadow_adds_no_ack_delay(self):
        li, ev = self.run_main("shadow", SECRET, stt_delay=0.5)
        names = [e[0] for e in ev]
        self.assertEqual(names, ["wake", "duck", "ack", "capture"])
        t = dict(ev)
        self.assertLess(t["ack"] - t["wake"], 0.1)                   # the 0.5 s STT did not hold the ack
        r = self.rows()[0]
        self.assertEqual(r["outcome"], "no_speech")                  # behaves as today
        self.assertIn("gate_match", r)                               # null if the row beat the check
        self.assertTrue(any("wake gate (shadow): match False" in m for m in self.logs))
        self.assertFalse(any(SECRET in m for m in self.logs))
        self.no_secret_on_disk()

    def test_shadow_row_gets_the_result(self):
        li, ev = self.run_main("shadow", "hey jarvis", stt_delay=0.0)
        r = self.rows()[0]
        self.assertEqual(r["gate_match"], True)
        self.assertIsInstance(r["gate_ms"], int)

    def test_on_reject_does_nothing(self):
        li, ev = self.run_main("on", SECRET)
        self.assertEqual([e[0] for e in ev], ["wake"])               # no duck, no ack, no capture
        self.assertNotIn("wake", li.vs.states)
        self.assertNotIn("listening", li.vs.states)
        self.assertEqual(self.rows()[0]["outcome"], "gate_reject")
        self.no_secret_on_disk()

    def test_on_match_goes_ahead(self):
        li, ev = self.run_main("on", "hey jarvis")
        self.assertEqual([e[0] for e in ev], ["wake", "duck", "ack", "capture"])
        self.assertEqual(self.rows()[0]["gate_match"], True)

    def test_off_main_loop_unchanged(self):
        li, ev = self.run_main("off", "hey jarvis")
        self.assertEqual([e[0] for e in ev], ["wake", "duck", "ack", "capture"])
        self.assertEqual(self.stt_calls, [])
        self.assertNotIn("gate_match", self.rows()[0])


class Report(unittest.TestCase):
    def test_gate_stats(self):
        sys.path.insert(0, "/opt/echo-assistant/echo-ops")
        import wakes_report as R
        rows = ([{"ts": 1.0 + i, "outcome": "command", "gate_match": True, "gate_ms": 300} for i in range(9)]
                + [{"ts": 20.0, "outcome": "command", "gate_match": None, "gate_ms": 1000}]
                + [{"ts": 30.0 + i, "outcome": "ignored", "gate_match": i == 0, "gate_ms": 280} for i in range(4)]
                + [{"ts": 40.0, "outcome": "gate_reject", "gate_match": False, "gate_ms": 250}]
                + [{"ts": 50.0, "outcome": "empty"}])
        g = R.summarize(rows)["gate"]
        self.assertEqual(g["n"], 15)
        self.assertEqual(g["by_result"], {"match": 10, "no match": 3, "no answer (null)": 1, "rejected (gate on)": 1})
        self.assertEqual(g["rate"], {"real": (9, 9), "false": (1, 4)})
        text = R.render(R.summarize(rows))
        self.assertIn("## Wake STT gate", text)
        self.assertIn("| real | 9 / 9 | 100 % |", text)
        self.assertIn("| false | 1 / 4 | 25 % |", text)
        self.assertIn("| gate reject | 1 |", text)
        self.assertIsNone(R.summarize(rows[-1:])["gate"])
        self.assertNotIn("Wake STT gate", R.render(R.summarize(rows[-1:])))


if __name__ == "__main__":
    unittest.main(verbosity=1)
