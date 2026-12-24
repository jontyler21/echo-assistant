"""Offline tests for tap to talk: the listener side (tap -> same flow as the wake word)
and the bridge's /api/voice_tap endpoints. No Echo, no microphone, no audio: the wake service is a
local stub that never detects, the speech model is a stub, and the bridge runs on aiohttp's test
server on 127.0.0.1.
Run: python3 -I test_tap.py"""
import array
import asyncio
import importlib.util
import math
import os
import sys
import time
import unittest
from unittest import mock

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
os.environ.pop("ECHO_TAP", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402

BRIDGE_SRC = os.environ.get("TAP_TEST_BRIDGE", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ha-scripts", "claude_bridge.py"))
QUIET, LOUD = 100, 3000


def chunk(level):
    a = array.array("h", (int(level * math.sqrt(2) * math.sin(2 * math.pi * 440 * i / L.RATE))
                          for i in range(L.CHUNK)))
    return a.tobytes()


class FakeStream:
    final = "turn on the kitchen lights"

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


def listener():
    lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
    lis.vs.set = lis.vs.level = lambda *a, **k: None
    lis.floor.extend([QUIET] * 40)
    return lis


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (L.WhisperStream, L.transcribe, L.media_duck.default, L.log, L.WAKE)
        L.WhisperStream = FakeStream
        L.media_duck.default = lambda *a, **k: type("D", (), {"api_paused": None, "_wake_thread": None})()
        self.logs = []
        L.log = self.logs.append

        async def transcribe(pcm):
            return FakeStream.final
        L.transcribe = transcribe

    def tearDown(self):
        L.WhisperStream, L.transcribe, L.media_duck.default, L.log, L.WAKE = self.saved


class TapState(Base):
    def test_kill_switch_default_on(self):
        self.assertTrue(L.TAP)

    def test_tap_kept_and_taken_once(self):
        lis = listener()
        self.assertTrue(lis.on_tap())
        self.assertTrue(lis.tap_evt.is_set())
        self.assertTrue(lis.take_tap())
        self.assertFalse(lis.tap_evt.is_set())
        self.assertFalse(lis.take_tap())

    def test_tap_ignored_while_listening(self):
        lis = listener()
        lis.in_capture = True
        self.assertFalse(lis.on_tap())
        self.assertIsNone(lis.tap_at)
        self.assertIn("tap ignored: already listening", self.logs)

    def test_tap_during_reply_cuts_it_and_is_kept(self):
        # a tap cuts the reply
        lis = listener()
        lis.mute_until = time.monotonic() + 5     # the Echo is speaking a reply
        stopped = []
        gen0 = getattr(lis, "say_gen", 0)
        with mock.patch.object(L, "stop_playback", lambda: stopped.append(1)):
            self.assertTrue(lis.on_tap())
            time.sleep(0.05)
        self.assertEqual((lis.mute_until, lis.barged, lis.say_gen), (0.0, True, gen0 + 1))
        self.assertEqual(stopped, [1])
        self.assertTrue(lis.take_tap())            # the tap itself still starts a session

    def test_stale_tap_dropped(self):
        lis = listener()
        lis.on_tap(now=100.0)
        self.assertFalse(lis.take_tap(now=100.0 + L.TAP_MAX_AGE + 1))


class TapWake(Base):
    """wake_session() returns on a tap with the same state a wake detection sets."""

    async def stub_wake(self):
        async def handle(r, w):
            try:
                while await r.read(65536):
                    pass                       # swallow audio; never detect
            finally:
                w.close()
        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        L.WAKE = ("127.0.0.1", srv.sockets[0].getsockname()[1])
        return srv

    def test_tap_while_waiting_for_the_wake_word(self):
        async def go():
            srv = await self.stub_wake()
            lis = listener()
            q = asyncio.Queue()

            async def feed():
                for _ in range(10):
                    await q.put((time.monotonic(), chunk(QUIET)))
                    await asyncio.sleep(0.01)
                lis.on_tap()

            f = asyncio.ensure_future(feed())
            t0 = time.monotonic()
            await asyncio.wait_for(lis.wake_session(q), 5)
            await f
            srv.close()
            return lis, time.monotonic() - t0

        lis, took = asyncio.run(go())
        self.assertTrue(lis.via_tap)
        self.assertEqual(lis.wake_ring, [])
        self.assertTrue(lis.ack_wanted())          # the ack always plays for a tap
        self.assertEqual(lis.start_wait, L.TAP_START_WAIT)
        self.assertTrue(lis.lat.get("tap"))
        self.assertLess(took, 2)
        self.assertTrue(any(m.startswith("TAP: listening without the wake word") for m in self.logs))

    def test_kept_tap_needs_no_wake_service(self):
        L.WAKE = ("127.0.0.1", 9)          # nothing listens: a connect would fail
        lis = listener()
        lis.on_tap()
        asyncio.run(asyncio.wait_for(lis.wake_session(asyncio.Queue()), 2))
        self.assertTrue(lis.via_tap)

    def test_wake_word_session_resets_tap_state(self):
        async def go():
            async def handle(r, w):
                await r.read(4096)
                w.write(b'{"type": "detection", "data": {"name": "hey_jarvis", "timestamp": 80}}\n')
                await w.drain()
                await asyncio.sleep(1)
                w.close()
            srv = await asyncio.start_server(handle, "127.0.0.1", 0)
            L.WAKE = ("127.0.0.1", srv.sockets[0].getsockname()[1])
            lis = listener()
            lis.via_tap, lis.start_wait = True, 99
            q = asyncio.Queue()
            for _ in range(3):
                await q.put((time.monotonic(), chunk(QUIET)))
            await asyncio.wait_for(lis.wake_session(q), 5)
            srv.close()
            return lis
        lis = asyncio.run(go())
        self.assertFalse(lis.via_tap)
        self.assertEqual(lis.start_wait, L.VAD_START_WAIT)


class TapCapture(Base):
    def run_capture(self, levels, start_wait=None):
        lis = listener()
        lis._tap_start(0)
        if start_wait is not None:
            lis.start_wait = start_wait

        async def go():
            q = asyncio.Queue()
            for i, v in enumerate(levels):
                await q.put((lis.t_wake + i * L.CHUNK_S, chunk(v)))
            return await lis.capture(q)
        return asyncio.run(go()), lis

    def test_tap_then_speech_is_transcribed(self):
        text, _ = self.run_capture([QUIET] * 3 + [LOUD] * 12 + [QUIET] * 20)
        self.assertEqual(text, FakeStream.final)

    def test_short_word_right_after_tap_is_kept(self):
        # "pause" said at once: with the wake word this would be dropped as the wake word's tail
        text, _ = self.run_capture([LOUD] * 4 + [QUIET] * 20)
        self.assertEqual(text, FakeStream.final)
        self.assertFalse(any("wake word tail" in m for m in self.logs))

    def test_tap_then_silence_times_out_cleanly(self):
        lis = listener()
        lis._tap_start(0)
        lis.start_wait = 0.3

        async def go():
            q = asyncio.Queue()

            async def feed():
                for _ in range(20):
                    await q.put((time.monotonic(), chunk(QUIET)))
                    await asyncio.sleep(0.03)
            f = asyncio.ensure_future(feed())
            r = await lis.capture(q)
            f.cancel()
            return r
        self.assertIsNone(asyncio.run(go()))
        self.assertTrue(any("no speech within" in m and "of the tap" in m for m in self.logs))


class TapWatch(Base):
    def run_watch(self, answers):
        lis = listener()
        taps = []
        lis.on_tap = lambda now=None: taps.append(1) or True
        it = iter(answers)

        def poll(since, wait):
            try:
                return next(it)
            except StopIteration:
                time.sleep(0.05)
                raise ConnectionError("done")

        async def go():
            t = asyncio.ensure_future(lis.tap_watch(poll))
            await asyncio.sleep(0.4)
            t.cancel()
        asyncio.run(go())
        return taps

    def test_baseline_then_new_tap(self):
        now = time.time()
        taps = self.run_watch([
            {"seq": 7, "ts": now - 500, "boot": 1, "now": now},      # baseline: an old tap, not served
            {"seq": 7, "ts": now - 500, "boot": 1, "now": now},      # long poll timed out
            {"seq": 8, "ts": now, "boot": 1, "now": now + 0.01},     # a new tap
        ])
        self.assertEqual(len(taps), 1)

    def test_bridge_restart_is_not_a_tap(self):
        now = time.time()
        taps = self.run_watch([
            {"seq": 7, "ts": now, "boot": 1, "now": now},
            {"seq": 0, "ts": 0.0, "boot": 2, "now": now},
        ])
        self.assertEqual(taps, [])

    def test_late_tap_skipped(self):
        now = time.time()
        taps = self.run_watch([
            {"seq": 1, "ts": now - 100, "boot": 1, "now": now},
            {"seq": 2, "ts": now - 60, "boot": 1, "now": now},
        ])
        self.assertEqual(taps, [])
        self.assertTrue(any(m.startswith("tap skipped") for m in self.logs))


def load_bridge():
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        return None
    spec = importlib.util.spec_from_file_location("claude_bridge_tap_test", BRIDGE_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BridgeTap(unittest.TestCase):
    def setUp(self):
        self.B = load_bridge()
        if self.B is None:
            self.skipTest("aiohttp not installed")

    def run_bridge(self, body):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        B = self.B

        async def go():
            main = TestClient(TestServer(B.create_app(), host="127.0.0.1"))
            local_app = web.Application()
            local_app.router.add_post("/api/voice_state", B.post_voice_state)
            local_app.router.add_get("/api/voice_tap", B.get_voice_tap)
            local = TestClient(TestServer(local_app, host="127.0.0.1"))
            await main.start_server()
            await local.start_server()
            try:
                return await body(B, main, local)
            finally:
                await main.close()
                await local.close()
        return asyncio.run(go())

    def test_tap_counted_and_long_poll_wakes(self):
        async def body(B, main, local):
            r = await local.get("/api/voice_tap?since=-1&wait=20")
            base = await r.json()
            self.assertEqual(base["seq"], 0)
            poll = asyncio.ensure_future(local.get(f"/api/voice_tap?since={base['seq']}&wait=20"))
            await asyncio.sleep(0.1)
            self.assertFalse(poll.done())
            t0 = time.monotonic()
            r = await main.post("/api/voice_tap", json={"tap": 1},
                                headers={"Origin": "http://192.0.2.20:8123"})
            self.assertEqual(r.status, 200)
            j = await r.json()
            self.assertEqual(j["seq"], 1)
            self.assertTrue(j["listener"])
            got = await (await poll).json()
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(got["seq"], 1)
            self.assertEqual(got["boot"], base["boot"])
            r = await main.post("/api/voice_tap", json={"tap": 1})      # a double tap
            self.assertTrue((await r.json())["dup"])
            r = await main.get("/api/voice_state")
            self.assertTrue((await r.json())["tap"])
        self.run_bridge(body)

    def test_guards(self):
        async def body(B, main, local):
            r = await main.post("/api/voice_tap", data="x", headers={"Content-Type": "text/plain"})
            self.assertEqual(r.status, 415)                 # a cross-site simple request cannot tap
            r = await main.post("/api/voice_tap", json={}, headers={"Origin": "http://evil.example"})
            self.assertEqual(r.status, 403)
            r = await main.get("/api/voice_tap")
            self.assertEqual(r.status, 405)                 # the tap count is read on the local port only
            r = await main.get("/api/voice_state")
            self.assertFalse((await r.json())["tap"])       # no listener polling yet: no Talk button
            self.assertEqual(B._tap["seq"], 0)
        self.run_bridge(body)


if __name__ == "__main__":
    unittest.main(verbosity=1)
