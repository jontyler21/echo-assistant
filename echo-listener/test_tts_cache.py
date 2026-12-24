"""Offline tests for the reply TTS disk cache. No network: the bridge TTS call is a stub.
Run: python3 -I test_tts_cache.py"""
import asyncio
import os
import sys
import tempfile
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402


class TTSCache(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.saved = L.http_json

        def fake(path, payload, timeout, raw=False):
            self.calls.append(payload["text"])
            return L.make_wav(b"\x01\x00" * 100, 24000)
        L.http_json = fake
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        L.http_json = self.saved

    def lis(self):
        x = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        x.tts_dir = self.dir
        return x

    def test_survives_a_restart(self):
        wav, cached = asyncio.run(self.lis().tts("Turned on the light."))
        self.assertFalse(cached)
        wav2, cached2 = asyncio.run(self.lis().tts("Turned on the light."))   # a new listener = a restart
        self.assertTrue(cached2)
        self.assertEqual(wav, wav2)
        self.assertEqual(self.calls, ["Turned on the light."])

    def test_claude_answers_not_on_disk(self):
        asyncio.run(self.lis().tts("The capital of Australia is Canberra.", cache=False))
        self.assertEqual(os.listdir(self.dir), [])

    def test_long_reply_not_cached(self):
        asyncio.run(self.lis().tts("x" * (L.TTS_CACHE_CHARS + 1)))
        self.assertEqual(os.listdir(self.dir), [])

    def test_pruned_to_max(self):
        old = L.TTS_DISK_MAX
        L.TTS_DISK_MAX = 3
        try:
            x = self.lis()
            for i in range(6):
                asyncio.run(x.tts(f"Reply {i}."))
        finally:
            L.TTS_DISK_MAX = old
        self.assertEqual(len([n for n in os.listdir(self.dir) if n.endswith(".wav")]), 3)

    def test_no_dir_no_disk(self):
        x = self.lis()
        x.tts_dir = None
        asyncio.run(x.tts("Done."))
        self.assertEqual(os.listdir(self.dir), [])


    def test_clock_cache_hit(self):
        x = self.lis()
        x.clock_cache["3:45 PM"] = L.make_wav(b"\x02\x00" * 10, 24000)
        wav, cached = asyncio.run(x.tts("3:45 PM"))
        self.assertTrue(cached)
        self.assertEqual(self.calls, [])

    def test_ha_formats(self):
        import time
        t = time.strptime("2026-11-23 15:45", "%Y-%m-%d %H:%M")
        self.assertEqual(L.ha_time_text(t), "3:45 PM")        # as HA said it on 2026-11-23
        self.assertEqual(L.ha_date_text(t), "November 23rd, 2026")
        self.assertEqual(L.ha_time_text(time.strptime("2026-11-23 00:05", "%Y-%m-%d %H:%M")), "12:05 AM")
        self.assertEqual(L.ha_date_text(time.strptime("2026-11-11", "%Y-%m-%d")), "November 11th, 2026")


if __name__ == "__main__":
    unittest.main()
