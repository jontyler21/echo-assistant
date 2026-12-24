"""Unit test of the wake-score patch helpers, run with the image's own Python:
  docker run --rm --entrypoint /usr/src/.venv/bin/python3 -v <this dir>:/patch:ro -v <this dir>/handler.py:/usr/src/wyoming_openwakeword/handler.py:ro \
      -w /usr/src <pinned image> /patch/test_handler_patch.py
"""
import io
import contextlib
import unittest
from unittest import mock

from wyoming_openwakeword import handler as H


class NoteProb(unittest.TestCase):
    def setUp(self):
        H._MAX_SINCE_LAST.clear()
        H._NEAR.clear()

    def run_frames(self, frames):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for t, p in frames:
                with mock.patch.object(H.time, "monotonic", return_value=t):
                    H._note_prob("hey_jarvis", p)
        return [ln for ln in out.getvalue().splitlines() if ln]

    def test_max_tracks(self):
        self.run_frames([(0, 0.02), (0.08, 0.3), (0.16, 0.05)])
        self.assertAlmostEqual(H._MAX_SINCE_LAST["hey_jarvis"], 0.3)

    def test_quiet_frames_print_nothing(self):
        self.assertEqual(self.run_frames([(i * 0.08, 0.05) for i in range(50)]), [])

    def test_near_line_rate_limited(self):
        lines = self.run_frames([(i * 0.08, 0.2) for i in range(40)])   # 3.2 s above 0.1
        self.assertIn(len(lines), (2, 3))       # at most one line per second
        self.assertTrue(all(ln.startswith("WAKE_NEAR name=hey_jarvis max=0.2000 ") for ln in lines))

    def test_near_window_closes_after_drop(self):
        lines = self.run_frames([(0.0, 0.4)] + [(0.08 * i, 0.01) for i in range(1, 15)])
        self.assertEqual(len(lines), 1)
        self.assertIn("max=0.4000", lines[0])

    def test_numpy_like_floats(self):
        import numpy as np
        self.run_frames([(0, float(np.float32(0.25)))])
        self.assertIsInstance(H._MAX_SINCE_LAST["hey_jarvis"], float)


if __name__ == "__main__":
    unittest.main(verbosity=2)
