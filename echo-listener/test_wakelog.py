"""Wake-word evidence log (echo_wakelog.py + the listener hooks, 2026-11-28): rows, outcomes, rotation, file modes,
and a fake Wyoming wake server that sends a Detection to Listener.wake_session(). No Echo, no audio played,
no network beyond 127.0.0.1, nothing written outside a temp dir.
Run: python3 -I test_wakelog.py"""
import array
import asyncio
import collections
import json
import os
import stat
import sys
import tempfile
import time
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_wakelog as W  # noqa: E402
import echo_listener as L  # noqa: E402


def read_lines(p):
    with open(p) as f:
        return f.read().splitlines()


def tone(amp, n=1280):
    return array.array("h", [amp if i % 2 else -amp for i in range(n)]).tobytes()


class Levels(unittest.TestCase):
    def test_dbfs(self):
        self.assertEqual(W.dbfs(32768), 0.0)
        self.assertEqual(W.dbfs(0), -120.0)
        self.assertAlmostEqual(W.dbfs(3277), -20.0, delta=0.1)

    def test_levels_of(self):
        d = W.levels_of([tone(3277), tone(328)], "before")
        self.assertAlmostEqual(d["before_peak_dbfs"], -20.0, delta=0.1)
        self.assertLess(d["before_rms_dbfs"], -20.0)
        self.assertEqual(W.levels_of([], "after"), {"after_rms_dbfs": None, "after_peak_dbfs": None})


class Outcome(unittest.TestCase):
    def test_outcomes(self):
        self.assertEqual(W.outcome(None, "", False), "no_speech")
        self.assertEqual(W.outcome("", "", False), "empty")
        self.assertEqual(W.outcome("So the garden chairs", "other:ignored", False), "ignored")
        self.assertEqual(W.outcome("go home", "nav", True), "command")
        self.assertEqual(W.outcome("how many ounces in a cup", "other", True, answered=True), "answered")
        self.assertEqual(W.outcome("it's a pretty garden", "other", True), "ha_reply")
        self.assertEqual(W.outcome("pause", "music", False), "command")
        self.assertEqual(W.outcome("hmm what", "other", False), "silent")
        self.assertTrue(set(W.FALSE_WAKE) <= set(W.OUTCOMES))

    def test_row_has_no_transcript(self):
        meta = {"ts": 1.0, "wake": "hey_jarvis", "stream_s": 2.0, "before_rms_dbfs": -40.0, "_t": 5, "x": 1}
        row = W.build_row(meta, "my secret banking words", "other", True, ha_code="no_intent_match")
        s = json.dumps(row)
        self.assertNotIn("banking", s)
        self.assertEqual((row["heard"], row["words"], row["outcome"]), ("text", 4, "ha_reply"))
        self.assertNotIn("_t", row)
        self.assertNotIn("x", row)


class Files(unittest.TestCase):
    def test_modes_and_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "wakes.jsonl")
            wl = W.WakeLog(p, max_bytes=200, keep=3)
            for i in range(40):
                wl.write({"i": i, "pad": "x" * 40})
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(p)).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            names = sorted(os.listdir(os.path.dirname(p)))
            self.assertEqual(names, ["wakes.jsonl", "wakes.jsonl.1", "wakes.jsonl.2", "wakes.jsonl.3"])
            for n in names:
                self.assertLessEqual(os.path.getsize(os.path.join(d, "sub", n)), 200 + 60)
            # newest rows in the live file, the older ones in .1, nothing beyond .3
            last = [json.loads(x)["i"] for x in read_lines(p)]
            older = [json.loads(x)["i"] for x in read_lines(p + ".1")]
            self.assertEqual(last[-1], 39)
            self.assertLess(max(older), min(last))

    def test_existing_dir_tightened(self):
        with tempfile.TemporaryDirectory() as d:
            sub = os.path.join(d, "s")
            os.makedirs(sub, mode=0o755)
            os.chmod(sub, 0o755)
            W.WakeLog(os.path.join(sub, "w.jsonl")).write({"a": 1})
            self.assertEqual(stat.S_IMODE(os.stat(sub).st_mode), 0o700)


class VS:
    state = "idle"

    def set(self, state, **kw):
        self.state = state

    def level(self, x):
        pass


class Args:
    wake = "hey_jarvis"
    inject = True        # no HA reads for volume / TV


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
    return li


class ListenerHooks(unittest.TestCase):
    def setUp(self):
        self._log, L.log = L.log, lambda m: None
        self.d = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.d.name, "wakes.jsonl")
        self._def, W._default = W._default, W.WakeLog(self.path)
        self._tap, L.TAP = L.TAP, False
        self._wl, L.WAKELOG = L.WAKELOG, True

    def tearDown(self):
        L.log, W._default, L.TAP, L.WAKELOG = self._log, self._def, self._tap, self._wl
        self.d.cleanup()

    def rows(self):
        with open(self.path) as f:
            return [json.loads(x) for x in f]

    def test_fake_detection_writes_one_row(self):
        """A fake openWakeWord on 127.0.0.1 answers with a Detection after 20 chunks (1.6 s of loud tone)."""
        async def go():
            async def server(r, w):
                n = 0
                while True:
                    try:
                        t, d, _ = await L.wy_recv(r)
                    except (ConnectionError, asyncio.IncompleteReadError):
                        return
                    if t == "audio-chunk":
                        n += 1
                        if n == 20:
                            w.write(json.dumps({"type": "detection",
                                                "data": {"name": "hey_jarvis", "timestamp": 1600}}).encode() + b"\n")
                            await w.drain()
                    # keep reading until the listener closes (a reset here would race its last send)
            srv = await asyncio.start_server(server, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            wake0, L.WAKE = L.WAKE, ("127.0.0.1", port)
            li = bare_listener()
            li.last_tts_end = time.monotonic() - 4.0       # the Echo finished a reply 4 s ago
            q = asyncio.Queue()
            for _ in range(40):
                q.put_nowait((time.monotonic(), tone(3277)))
            try:
                await asyncio.wait_for(li.wake_session(q), 10)
            finally:
                L.WAKE = wake0
                srv.close()
            self.assertIsNotNone(li.wake_meta)
            # the first second after the wake: capture() feeds these (here directly, as capture does)
            for _ in range(5):
                li.wake_meta["_after"].add(tone(328))
            li.lat["route"] = "other:ignored"
            li.snap_wake("So the garden chairs were here")
            th = li.write_wake_row("So the garden chairs were here")
            th.join(5)
            self.assertIsNone(li.wake_meta)
        asyncio.run(go())
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["wake"], r["stream_s"], r["outcome"], r["words"]), ("hey_jarvis", 1.6, "ignored", 6))
        self.assertAlmostEqual(r["before_peak_dbfs"], -20.0, delta=0.2)
        self.assertAlmostEqual(r["after_peak_dbfs"], -40.0, delta=0.2)
        self.assertGreaterEqual(r["since_tts_s"], 3.9)
        self.assertNotIn("garden", json.dumps(r))
        for k in ("music", "tv_on", "volume", "floor_rms", "ha_code", "tier_reason", "spoke"):
            self.assertIn(k, r)

    def test_no_speech_row_and_spoke_flag(self):
        li = bare_listener()
        li.wake_meta = li.new_wake_meta("hey_jarvis", None, 16000, [tone(100)])
        li.write_wake_row(None).join(5)
        li.wake_meta = li.new_wake_meta("hey_jarvis", 500, 0, [])
        li.lat = {"route": "other", "ha_code": "no_intent_match"}
        li.say_gen += 1                                   # the Echo spoke HA's reply
        li.snap_wake("It's a pretty garden.")
        li.say_gen += 1                                   # a follow-up turn spoke too: not this wake's outcome
        li.lat = {"route": "nav"}
        li.write_wake_row("go home").join(5)
        a, b = self.rows()
        self.assertEqual((a["outcome"], a["heard"], a["stream_s"]), ("no_speech", None, 1.0))
        self.assertEqual((b["outcome"], b["ha_code"], b["spoke"]), ("ha_reply", "no_intent_match", True))

    def test_tap_is_not_logged(self):
        li = bare_listener()
        li.wake_meta = {"stale": True}
        li._tap_start(0)
        self.assertIsNone(li.wake_meta)

    def test_write_failure_never_raises(self):
        li = bare_listener()
        W._default = W.WakeLog("/proc/nope/wakes.jsonl")
        li.wake_meta = li.new_wake_meta("hey_jarvis", 1, 0, [])
        li.write_wake_row("").join(5)       # logs "wake log write failed", no exception


class Scores(unittest.TestCase):
    """Wake score from the patched wake container: event fields, log fallback, report histograms."""

    def setUp(self):
        self._log, L.log = L.log, lambda m: None
        self.d = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.d.name, "wakes.jsonl")
        self._def, W._default = W._default, W.WakeLog(self.path)
        self._tap, L.TAP = L.TAP, False
        self._wl, L.WAKELOG = L.WAKELOG, True

    def tearDown(self):
        L.log, W._default, L.TAP, L.WAKELOG = self._log, self._def, self._tap, self._wl
        self.d.cleanup()

    def rows(self):
        with open(self.path) as f:
            return [json.loads(x) for x in f]

    def detect_with(self, data):
        async def go():
            async def server(r, w):
                n = 0
                while True:
                    try:
                        t, d, _ = await L.wy_recv(r)
                    except (ConnectionError, asyncio.IncompleteReadError):
                        return
                    if t == "audio-chunk":
                        n += 1
                        if n == 5:
                            w.write(json.dumps({"type": "detection", "data": data}).encode() + b"\n")
                            await w.drain()
            srv = await asyncio.start_server(server, "127.0.0.1", 0)
            wake0, L.WAKE = L.WAKE, ("127.0.0.1", srv.sockets[0].getsockname()[1])
            li = bare_listener()
            li.last_tts_end = None
            q = asyncio.Queue()
            for _ in range(20):
                q.put_nowait((time.monotonic(), tone(1000)))
            try:
                await asyncio.wait_for(li.wake_session(q), 10)
            finally:
                L.WAKE = wake0
                srv.close()
            li.write_wake_row(None).join(5)
            return li
        return asyncio.run(go())

    def test_event_score_reaches_the_row(self):
        li = self.detect_with({"name": "hey_jarvis", "timestamp": 400, "speaker": None,
                               "score": 0.9242, "score_max_since_last": 0.3262})
        r = self.rows()[0]
        self.assertEqual((r["score"], r["score_max_since_last"], r["score_src"]), (0.9242, 0.3262, "event"))
        self.assertIsNone(li.det_score)                    # consumed: never reused by a later wake

    def test_stock_event_gives_none(self):
        self.detect_with({"name": "hey_jarvis", "timestamp": 400})
        r = self.rows()[0]
        self.assertEqual((r["score"], r["score_max_since_last"], r["score_src"]), (None, None, None))

    def test_bad_values_ignored(self):
        self.assertEqual(W.score_fields({"score": "x", "score_max_since_last": 7})["score"], None)
        self.assertEqual(W.score_fields({"score": 0.7})["score_src"], "event")

    def test_log_fallback(self):
        text = ("INFO:root:Ready\n"
                "WAKE_NEAR name=hey_jarvis max=0.2000 wall=990.000\n"
                "WAKE_SCORE name=hey_jarvis prob=0.61 max_since_last=0.45 ts=100 wall=900.000\n"
                "WAKE_SCORE name=hey_jarvis prob=0.88 max_since_last=0.12 ts=200 wall=1000.200\n")
        self.assertEqual(W.parse_score_lines(text, 1000.5),
                         {"score": 0.88, "score_max_since_last": 0.12, "score_src": "log"})
        self.assertIsNone(W.parse_score_lines(text, 1100.0))           # nothing within 3 s
        self.assertIsNone(W.parse_score_lines(text, 1000.5, name="alexa"))

        class R:
            stdout, stderr = text, ""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return R()
        self.assertEqual(W.score_from_logs(1000.5, "hey_jarvis", run=run)["score"], 0.88)
        self.assertEqual(calls[0][:4], ["docker", "logs", "--since", "60s"])

        def boom(cmd, **kw):
            raise OSError("no docker")
        self.assertEqual(W.score_from_logs(1000.5, run=boom),
                         {"score": None, "score_max_since_last": None, "score_src": None})

    def test_report_histogram_and_proposal(self):
        sys.path.insert(0, "/opt/echo-assistant/echo-ops")
        import wakes_report as R
        rows = ([{"ts": 1000.0 + i, "outcome": "command", "score": 0.95, "score_max_since_last": 0.3} for i in range(25)]
                + [{"ts": 2000.0 + i, "outcome": "ignored", "score": 0.55, "score_max_since_last": 0.4} for i in range(6)]
                + [{"ts": 3000.0, "outcome": "empty"}])                 # no score: left out of the histograms
        s = R.summarize(rows)
        self.assertEqual((len(s["scores"]["real"]), len(s["scores"]["false"])), (25, 6))
        self.assertEqual(s["proposal"]["false_dropped"], 6)
        self.assertGreater(s["proposal"]["threshold"], R.THRESHOLD)
        text = R.render(s)
        self.assertIn("| 0.9 to 1.0 | 25 | 0 |", text)
        self.assertIn("| 0.5 to 0.6 | 0 | 6 |", text)
        self.assertIn("Proposal for the owner, not applied", text)
        self.assertIsNone(R.summarize(rows[:10])["proposal"])          # too few scored wakes


class Report(unittest.TestCase):
    def test_summary_and_note(self):
        sys.path.insert(0, "/opt/echo-assistant/echo-ops")
        import wakes_report as R
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "wakes.jsonl")
            wl = W.WakeLog(p, max_bytes=300)
            base = {"before_rms_dbfs": -50.0, "since_tts_s": None, "music": False, "tv_on": False}
            rows = [dict(base, ts=1000.0, outcome="command"),
                    dict(base, ts=2000.0, outcome="ha_reply", tv_on=True),
                    dict(base, ts=3000.0, outcome="ignored", since_tts_s=3.0),
                    dict(base, ts=4000.0, outcome="empty", before_rms_dbfs=-20.0),
                    dict(base, ts=5000.0, outcome="answered", synthetic=True)]
            for r in rows:
                wl.write(r)
            self.assertTrue(os.path.exists(p + ".1"))          # read across the rotated copies too
            s = R.summarize(R.load(p))
            self.assertEqual((s["n"], s["false"]), (4, 3))
            self.assertEqual(s["by_group"], {"real": 1, "spoke (HA no-match)": 1, "ignored": 1, "empty": 1})
            self.assertEqual(s["by_cause"]["TV on"], (1, 1))
            self.assertEqual(s["by_cause"]["none of these"], (0, 1))
            note = os.path.join(d, "stats.md")
            R.main(["--log", p, "--note", note])
            with open(note) as f:
                text = f.read()
            self.assertIn("4 wakes", text)
            self.assertIn("No scored wakes yet", text)
            self.assertEqual(sorted(os.listdir(d)), sorted(["stats.md"] + [x for x in os.listdir(d) if x.startswith("wakes")]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
