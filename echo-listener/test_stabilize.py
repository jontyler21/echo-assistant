"""Stabilize sweep 2026-11-25: races between the listener's background tasks. Offline: adb and HTTP are stubs.
Run: python3 -I test_stabilize.py"""
import os
import sys
import threading
import time
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402


class PagesLock(unittest.TestCase):
    def test_two_readers_never_share_the_forward(self):
        """The idle-art probe and a navigation check both read pages through host port 9390: one at a time."""
        events, active, worst = [], [0], [0]
        lock = threading.Lock()

        def fake_adb(args, timeout=6):
            if args[:1] == ["shell"]:
                return "1234\n"
            if args[:1] == ["forward"]:
                with lock:
                    if args[1] == "--remove":
                        active[0] -= 1
                        events.append("remove")
                    else:
                        active[0] += 1
                        worst[0] = max(worst[0], active[0])
                        events.append("add")
                time.sleep(0.05)
                return ""
            return ""

        class Resp:
            def __enter__(self):
                time.sleep(0.05)
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'[{"url": "http://h/local/dashboard.html", "description": "{}"}]'

        saved = (L._adb_run, L.urllib.request.urlopen)
        L._adb_run = fake_adb
        L.urllib.request.urlopen = lambda *a, **k: Resp()
        try:
            out = []
            ts = [threading.Thread(target=lambda: out.append(L.wallpanel_pages())) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
        finally:
            L._adb_run, L.urllib.request.urlopen = saved
        self.assertEqual(worst[0], 1, events)
        self.assertEqual(out, [["http://h/local/dashboard.html"]] * 4)


if __name__ == "__main__":
    unittest.main(verbosity=1)
