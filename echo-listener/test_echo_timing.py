#!/usr/bin/env python3
"""echo_timing: numbers and fixed names only, private files, a readable summary; and the listener writes one row per request."""
import asyncio
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.update(HOME=TMP, ECHO_TIMING_PATH=TMP + "/state/timings.jsonl", ECHO_HEARD_LOG="", ECHO_TIMING_LOG="on")
import echo_listener as L  # noqa: E402
import echo_timing as T  # noqa: E402

LAT = {"t_wake": 1.0, "t_voice_end": 100.0, "t_pub": 100.9, "route": "brain:timer", "how": "early", "stt": "speculative", "gate_ms": 88,
       "wake_ms": 320.4, "speech_ms": 1500.0, "endpoint_ms": 480.6, "stt_ms": 0.2, "brain_ms": 310.0, "music_ms": 2100.4, "tts_ms": 95.0, "tts_cached": False, "parts": 1,
       "publish_ms": 6.0, "play_ms": 120.0, "play_src": "mic", "only_heard": "secret words", "ha_code": "secret words"}


class Rows(unittest.TestCase):
    def test_every_stage_and_the_totals(self):
        r = T.build_row(LAT, now=5)
        self.assertEqual((r["ts"], r["route"], r["brain_ms"], r["music_ms"], r["gate_ms"], r["endpoint_ms"]), (5, "brain:timer", 310, 2100, 88, 481))
        self.assertEqual((r["to_publish_ms"], r["to_sound_ms"]), (900, 1020))
        self.assertIs(r["tts_cached"], False)

    def test_words_never_get_in(self):
        r = T.build_row({**LAT, "route": "buy Milk tomorrow", "how": "secret words", "stt_ms": "secret words", "text": "secret words"})
        self.assertEqual(r["route"], "other")
        self.assertNotIn("stt_ms", r)
        self.assertNotRegex(json.dumps(r).lower(), "secret|milk")

    def test_missing_and_impossible_numbers(self):
        r = T.build_row({"route": "home", "play_ms": float("nan"), "nav_ms": True, "t_pub": 3.0}, now=1)
        self.assertEqual(r, {"ts": 1, "route": "home"})


class Files(unittest.TestCase):
    def test_private_and_read_back_across_a_roll(self):
        path = tempfile.mkdtemp() + "/d/t.jsonl"
        w = T.echo_wakelog.WakeLog(path, max_bytes=60, keep=3)
        for i in range(4):
            w.write({"ts": i, "route": "home", "nav_ms": 700 + i})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        with open(path, "a") as f:
            f.write('{"ts": 9, "rou')
        self.assertEqual([r["ts"] for r in T.read(path)], [0, 1, 2, 3])


class Report(unittest.TestCase):
    def test_summary_is_nearest_rank(self):
        self.assertEqual(T.summary([7]), (1, 7, 7, 7))
        self.assertEqual(T.summary(range(10, 0, -1)), (10, 5, 9, 10))

    def test_text(self):
        out = T.report([T.build_row(LAT), T.build_row({"route": "home", "nav_ms": 700})])
        self.assertIn("2 requests", out)
        self.assertRegex(out, r"brain +1 +310 +310 +310")
        self.assertRegex(out, r"brain:timer +1 +1020")
        self.assertIn("No timings yet", T.report([]))

    def test_runs_as_the_docs_say(self):
        r = subprocess.run([sys.executable, "-I", os.path.abspath(T.__file__)], capture_output=True, text=True,
                           env={**os.environ, "ECHO_TIMING_PATH": TMP + "/none.jsonl"})
        self.assertEqual((r.returncode, r.stdout.strip()[:14]), (0, "No timings yet"), r.stderr)


class Listener(unittest.TestCase):
    def go(self, lat, inject=None):
        lis = L.Listener(type("A", (), {"once": True, "inject": inject, "show": False, "wake": "hey_jarvis"})())
        lis.lat = dict(lat)
        out = io.StringIO()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(T.PATH)
        with contextlib.redirect_stdout(out):
            lis.log_latency()
            for th in threading.enumerate():
                if th.name == "echo-timing":
                    th.join(5)
        return out.getvalue(), T.read()

    def test_one_row_per_request_and_the_model_is_in_the_line(self):
        out, rows = self.go(LAT)
        self.assertIn("| brain 310", out)
        self.assertIn("gate 88", out)
        self.assertIn("speech end->publish 900, ->sound 1020", out)
        self.assertEqual([(r["route"], r["to_sound_ms"]) for r in rows], [("brain:timer", 1020)])

    def test_nothing_without_a_request_for_a_recording_or_when_off(self):
        self.assertEqual(self.go({"wake_ms": 5}), ("", []))
        self.assertEqual(self.go(LAT, inject="x.wav")[1], [])
        with mock.patch.object(T, "ENABLED", False):
            self.assertEqual(self.go(LAT)[1], [])

    def test_a_full_disk_costs_only_the_row(self):
        with mock.patch.object(T, "write", side_effect=OSError(28, "No space left")):
            out, rows = self.go(LAT)
        self.assertIn("timing log write failed: OSError", out)
        self.assertEqual(rows, [])


class Music(unittest.TestCase):
    def test_the_spotify_step_is_timed(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lambda *a, **k: None
        lis.lat = {"route": "brain:music"}

        async def say(*a, **k):
            return None
        lis.say = say

        def play(q, raw=None):
            time.sleep(0.05)
            return "Playing Kind of Blue."
        with mock.patch.object(L.spotify_echo, "playing", lambda: False), mock.patch.object(L.spotify_echo, "play", play), contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(lis.music("play kind of blue", "play:kind of blue"))
        self.assertGreaterEqual(T.build_row(lis.lat)["music_ms"], 50)


if __name__ == "__main__":
    unittest.main()
