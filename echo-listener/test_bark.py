#!/usr/bin/env python3
"""Tests for echo_bark. Run: python3 test_bark.py (the last test needs the bark venv and bwrap)."""
import os
import sys
import tempfile
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_bark as b
import echo_lists


class HA:
    def __init__(self, state="<not connected>"):
        self.value, self.sent, self.down = state, [], False

    def state(self, entity):
        if self.down:
            raise OSError
        return {"state": self.value}

    def service(self, domain, service, data):
        self.sent.append((domain, service, data))


class Watch(unittest.TestCase):
    def make(self, state="<not connected>", score=0.9):
        self.t = 0.0
        ha = HA(state)
        w = b.BarkWatch(ha, score=lambda _b: (score, score, 0.0), clock=lambda: self.t)
        w.refresh()
        return ha, w

    def bark(self, w, n, step=2):
        for _ in range(n):
            self.t += step
            w.heard(b"")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clips = os.path.join(tmp.name, "clips")
        patch = mock.patch.object(b, "CLIP_DIR", self.clips)
        patch.start()
        self.addCleanup(patch.stop)

    def test_clip_saved_only_with_an_alert(self):
        ha, w = self.make()
        block = b"\1\0" * (b.BLOCK // 2)
        for _ in range(b.HITS - 1):
            self.t += 2
            w.heard(block)
        self.assertFalse(os.path.exists(self.clips))
        for _ in range(20):
            self.t += 2
            w.heard(block)
        (name,) = os.listdir(self.clips)
        path = os.path.join(self.clips, name)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with wave.open(path) as f:
            self.assertEqual((f.getframerate(), f.getnchannels(), f.getnframes()), (16000, 1, b.HITS * b.BLOCK // 2))

    def test_only_the_newest_clips_stay(self):
        os.makedirs(self.clips)
        for i in range(b.KEEP_CLIPS + 3):
            open(os.path.join(self.clips, f"bark-20200101-{i:06d}.wav"), "w").close()
        open(os.path.join(self.clips, "other.txt"), "w").close()
        new = b.save_clip(b"\0\0", self.clips)
        left = sorted(os.listdir(self.clips))
        self.assertEqual(len(left), b.KEEP_CLIPS + 1)
        self.assertIn(new, left)
        self.assertIn("other.txt", left)

    def title(self, scores):
        self.t = 0.0
        ha = HA()
        it = iter(scores)
        w = b.BarkWatch(ha, score=lambda _b: next(it), clock=lambda: self.t)
        w.refresh()
        for _ in scores:
            self.t += 1
            w.heard(b"")
        return ha.sent[0][2]["title"]

    def test_title_says_bark_whine_or_neither(self):
        # (dog, bark, whine); the whine rows are from a confirmed whine
        whine = [(0.67, 0.26, 0.80), (0.67, 0.33, 0.67), (0.67, 0.33, 0.67), (0.41, 0.26, 0.08), (0.67, 0.33, 0.67)]
        self.assertEqual(self.title(whine), "The dog is whining")
        self.assertEqual(self.title([(0.9, 0.8, 0.1)] * b.HITS), "The dog is barking")
        self.assertEqual(self.title([(0.5, 0.2, 0.1)] * b.HITS), "The dog is making noise")

    def titles(self, scores):
        self.t = 0.0
        ha = HA()
        it = iter(scores)
        w = b.BarkWatch(ha, score=lambda _b: next(it), clock=lambda: self.t)
        w.refresh()
        for _ in scores:
            self.t += 1
            w.heard(b"")
        return [m[2]["title"].split()[-1] for m in ha.sent]

    def test_barking_breaks_through_after_a_whine_alert(self):
        whine, bark = [(0.9, 0.1, 0.8)], [(0.9, 0.8, 0.1)]
        start = whine * b.HITS
        self.assertEqual(self.titles(start + bark * (b.BARK_BREAK - 1) + whine * 5), ["whining"])
        self.assertEqual(self.titles(start + bark * 20), ["whining", "barking"])      # once, then quiet again
        self.assertEqual(self.titles(start + whine * 20), ["whining"])
        self.assertEqual(self.titles(bark * 30), ["barking"])

    def test_away_states(self):
        for s in ("<not connected>", "CoffeeShop"):
            self.assertTrue(b.is_away(s), s)
        for s in ("HomeWifi", "unknown", "unavailable", None, ""):
            self.assertFalse(b.is_away(s), s)

    def test_alert_after_enough_barks_then_quiet(self):
        ha, w = self.make()
        self.bark(w, b.HITS - 1)
        self.assertEqual(ha.sent, [])
        self.bark(w, 20)
        self.assertEqual(len(ha.sent), 1)
        self.assertEqual(ha.sent[0][:2], ("notify", b.NOTIFY))
        self.assertEqual(ha.sent[0][2]["data"]["clickAction"], b.CAMERA_URL)
        self.t += b.QUIET_S
        self.bark(w, b.HITS)
        self.assertEqual(len(ha.sent), 2)

    def test_the_alert_links_to_the_video_clip_of_the_barking(self):
        ha, w = self.make()
        asked = []
        w.video_clip = lambda: asked.append(1) or "2026-12-17/131500-bark.mp4"
        self.bark(w, b.HITS)
        self.assertEqual(asked, [1])
        data = ha.sent[0][2]
        self.assertEqual(data["data"]["clickAction"], b.CAMERA_URL.split("#")[0] + "#clip=2026-12-17/131500-bark.mp4")
        self.assertIn("Tap to watch it.", data["message"])

    def test_no_clip_or_a_failing_request_keeps_the_camera_link(self):
        for clip in (lambda: None, lambda: 1 / 0):
            ha, w = self.make()
            w.video_clip = clip
            self.bark(w, b.HITS)
            self.assertEqual(ha.sent[0][2]["data"]["clickAction"], b.CAMERA_URL)
            self.assertIn("Tap to open the camera.", ha.sent[0][2]["message"])

    def test_request_video_clip_reads_and_checks_the_name(self):
        import http.server
        import threading
        answers = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                code, body = answers.pop(0)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        answers[:] = [(200, b'{"name": "2026-12-17/131500-bark.mp4"}'), (409, b'{"error": "paused"}'),
                      (200, b'{"name": "../../etc/passwd"}'), (200, b"not json")]
        self.assertEqual(b.request_video_clip(base), "2026-12-17/131500-bark.mp4")
        self.assertIsNone(b.request_video_clip(base))
        self.assertIsNone(b.request_video_clip(base))
        self.assertIsNone(b.request_video_clip(base))
        self.assertIsNone(b.request_video_clip("http://127.0.0.1:1", timeout=1))     # dog-camera down

    def test_spread_out_barks_do_not_alert(self):
        ha, w = self.make()
        self.bark(w, 20, step=b.SPAN_S / 3)
        self.assertEqual(ha.sent, [])

    def test_quiet_sounds_do_not_count(self):
        ha, w = self.make(score=b.SCORE - 0.01)
        self.bark(w, 30)
        self.assertEqual(ha.sent, [])

    def test_at_home_audio_is_not_even_buffered(self):
        ha, w = self.make(state="HomeWifi")
        w.feed(b"\0" * b.BLOCK * 3)
        self.assertEqual((len(w.buf), w.q.qsize(), w.thread), (0, 0, None))

    def test_got_home_just_before_the_alert(self):
        ha, w = self.make()
        self.bark(w, b.HITS - 1)
        ha.value = "HomeWifi"
        self.bark(w, 1)
        self.assertEqual(ha.sent, [])

    def test_home_assistant_down_keeps_last_state(self):
        ha, w = self.make()
        ha.down = True
        self.assertTrue(w.refresh())

    def test_uses_the_real_client_method(self):
        self.assertTrue(callable(getattr(echo_lists.HAClient, "service", None)))

    def test_broken_scorer_scores_zero(self):
        s = b.Scorer(cmd=["false"])
        self.assertEqual(s(b"\0" * b.BLOCK), (0.0, 0.0, 0.0))

    @unittest.skipUnless(os.path.exists(b.PYTHON), "bark venv not installed")
    def test_real_model_silence_and_noise_are_not_dogs(self):
        s = b.Scorer()
        self.addCleanup(s.close)
        for block in (b"\0" * b.BLOCK, os.urandom(b.BLOCK)):
            self.assertLess(max(s(block)), b.SCORE)


if __name__ == "__main__":
    unittest.main()
