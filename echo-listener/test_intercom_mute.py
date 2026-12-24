"""The listener's intercom mute file. Run: python3 -I test_intercom_mute.py"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as el  # noqa: E402


class Mute(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        el.INTERCOM_MUTE_FILE = os.path.join(self.d.name, "intercom-mute")
        el._intercom_cache[:] = [0.0, 0.0]

    def tearDown(self):
        self.d.cleanup()

    def put(self, text):
        with open(el.INTERCOM_MUTE_FILE, "w") as f:
            f.write(text)
        el._intercom_cache[0] = 0.0

    def test_cases(self):
        self.assertFalse(el.intercom_muted())                 # no file
        self.put(f"{time.time() + 5:.3f}\n")
        self.assertTrue(el.intercom_muted())
        self.put(f"{time.time() - 1:.3f}\n")
        self.assertFalse(el.intercom_muted())
        self.put("garbage")
        self.assertFalse(el.intercom_muted())
        self.put(f"{time.time() + 3600:.3f}")                 # far future: ignored, never deaf for long
        self.assertFalse(el.intercom_muted())

    def test_listener_muted_uses_it(self):
        obj = el.Listener.__new__(el.Listener)
        obj.mute_until = 0.0
        self.assertFalse(obj.muted())
        self.put(f"{time.time() + 5:.3f}")
        self.assertTrue(obj.muted())


if __name__ == "__main__":
    unittest.main(verbosity=1)
