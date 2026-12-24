"""Offline tests for the host-side pre-EQ: echo_preeq.py and its hooks in echo_listener
(play_wav, install_chime, ECHO_PREEQ kill switch). No Echo, no audio: play_wav's file write and MQTT
publish are replaced by stubs.
Run: python3 -I test_preeq.py"""
import math
import os
import struct
import sys
import time
import unittest

import numpy as np

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
os.environ.pop("ECHO_PREEQ", None)
os.environ.pop("ECHO_PREEQ_FILE", None)
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_preeq as P  # noqa: E402
import echo_listener as L  # noqa: E402


def wav_of(x, rate):
    x = np.asarray(x, dtype=float)
    return P.write_wav(x.reshape(len(x), 1), rate)


def speechlike(rate, secs, seed=1, level=0.3):
    """Vowel-ish test signal: 180 Hz pulse train through formant-ish resonances, with silence around."""
    rng = np.random.default_rng(seed)
    n = int(rate * secs)
    t = np.arange(n) / rate
    f0 = 180 * (1 + 0.05 * np.sin(2 * np.pi * 3 * t))
    ph = 2 * np.pi * np.cumsum(f0) / rate
    v = sum(np.sin(k * ph) / k for k in range(1, 20)) + 0.05 * rng.standard_normal(n)
    env = np.clip(np.sin(np.pi * t / secs) * 3, 0, 1)
    sil = np.zeros(int(0.2 * rate))
    y = np.concatenate([sil, v * env, sil])
    return level * y / np.max(np.abs(y))


class PreEQ(unittest.TestCase):
    def test_pinned_eq_file_loads(self):
        doc = P.load_doc()
        self.assertTrue(os.path.samefile(P.EQ_FILE, os.path.join(HERE, "preeq.json")))
        self.assertGreaterEqual(len(doc["filters"]), 1)
        self.assertEqual(doc["filters"][0]["type"], "hpf")
        self.assertLessEqual(float(doc.get("gain_db", 0)), P.MAX_GAIN_DB)

    def test_response_cuts_bass_keeps_voice_band(self):
        f = P.load_eq()
        r = P.response_db(f, 48000, [150, 1000, 3000])
        self.assertLess(r[0], -6)                   # the measured 150 Hz hump is cut
        self.assertLess(abs(r[1]), 1.0)             # 1 kHz untouched
        self.assertLessEqual(max(P.response_db(f, 48000, np.geomspace(50, 20000, 400))), 3.0 + 1e-6)

    def test_24k_to_48k_same_duration(self):
        x = speechlike(24000, 1.5)
        out = P.process_wav(wav_of(x, 24000))
        y, r = P.read_wav(out)
        self.assertEqual(r, 48000)
        self.assertEqual(len(y), 2 * len(x))        # same length in seconds: seam timing unchanged

    def test_flat_passthrough_at_48k(self):
        x = speechlike(48000, 1.0, level=0.2)
        y, r = P.process(x[:, None], 48000, filters=[], gain_db=0.0)
        self.assertEqual(r, 48000)
        nf = int(P.FADE_S * 48000)
        self.assertLess(np.max(np.abs(y[:-nf, 0] - x[:-nf])), 1e-9)

    def test_limiter_ceiling_and_untouched_when_quiet(self):
        x = np.sin(2 * np.pi * 1000 * np.arange(48000) / 48000)          # 0 dBFS
        y, _ = P.process(x[:, None], 48000, filters=[], gain_db=3.0)
        self.assertLessEqual(np.max(np.abs(y)), 10 ** (P.CEIL_DBFS / 20) + 1e-9)
        q = 0.1 * x
        yq, _ = P.process(q[:, None], 48000, filters=[], gain_db=0.0)
        self.assertLess(np.max(np.abs(yq[:-480, 0] - q[:-480])), 1e-9)

    def test_parts_get_the_same_gain(self):
        """Streamed reply: a quiet part and a louder part (both under the ceiling) are each processed
        alone; each must equal the same slice processed as one piece (no per-part normalisation)."""
        a = speechlike(24000, 1.0, seed=2, level=0.15)
        b = speechlike(24000, 1.0, seed=3, level=0.4)
        f = P.load_eq()
        ya, _ = P.process(a[:, None], 24000, f, 0.0)
        yb, _ = P.process(b[:, None], 24000, f, 0.0)
        ra = np.sqrt(np.mean(ya[:, 0] ** 2)) / np.sqrt(np.mean(P.upsample_int(a, 2) ** 2))
        rb = np.sqrt(np.mean(yb[:, 0] ** 2)) / np.sqrt(np.mean(P.upsample_int(b, 2) ** 2))
        self.assertLess(abs(20 * math.log10(ra / rb)), 0.5)

    def test_no_click_at_edges(self):
        x = speechlike(24000, 1.0)
        y, _ = P.read_wav(P.process_wav(wav_of(x, 24000)))
        self.assertLess(abs(y[0, 0]), 0.002)
        self.assertLess(abs(y[-1, 0]), 0.002)
        # a clip that ends mid-sound (worst case) still fades to zero
        z = np.sin(2 * np.pi * 440 * np.arange(12000) / 24000) * 0.5
        yz, _ = P.read_wav(P.process_wav(wav_of(z, 24000)))
        self.assertLess(abs(yz[-1, 0]), 0.002)
        self.assertLess(np.max(np.abs(np.diff(yz[-500:, 0]))), 0.05)

    def test_bad_input_passes_through(self):
        for bad in (b"", b"not a wav at all", b"RIFF\x00\x00\x00\x00WAVE"):
            self.assertEqual(P.process_wav(bad), bad)
        empty = wav_of(np.zeros(0), 24000)
        self.assertEqual(P.process_wav(empty), empty)

    def test_missing_eq_file_still_resamples(self):
        old = P.EQ_FILE
        try:
            P.EQ_FILE = "/nonexistent/preeq.json"
            y, r = P.read_wav(P.process_wav(wav_of(speechlike(24000, 0.5), 24000)))
            self.assertEqual(r, 48000)
        finally:
            P.EQ_FILE = old

    def test_fast_enough(self):
        x = wav_of(speechlike(24000, 3.0), 24000)
        P.process_wav(x)
        t = time.monotonic()
        P.process_wav(x)
        self.assertLess(time.monotonic() - t, 0.25)


class ListenerHooks(unittest.TestCase):
    def setUp(self):
        self.saved = (L.mqtt_publish, L.WAV_HOST_PATH, L.CHIME_HOST_PATH, L.PREEQ)
        self.pub = []
        L.mqtt_publish = lambda topic, payload: self.pub.append(payload)
        tmp = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"test_preeq_{os.getpid()}")
        os.makedirs(tmp, exist_ok=True)
        self.tmp = tmp
        L.WAV_HOST_PATH = os.path.join(tmp, "reply.wav")
        L.CHIME_HOST_PATH = os.path.join(tmp, "chime.wav")

    def tearDown(self):
        L.mqtt_publish, L.WAV_HOST_PATH, L.CHIME_HOST_PATH, L.PREEQ = self.saved
        for n in ("reply.wav", "chime.wav"):
            try:
                os.remove(os.path.join(self.tmp, n))
            except OSError:
                pass
        os.rmdir(self.tmp)

    def test_default_on_play_wav_shapes_and_keeps_length(self):
        self.assertTrue(L.PREEQ)
        x = speechlike(24000, 1.0)
        wav = L.make_wav((np.round(x * 32767).astype("<i2")).tobytes(), 24000)
        secs = L.play_wav(wav)
        self.assertAlmostEqual(secs, L.wav_seconds(wav), places=3)
        sent = open(L.WAV_HOST_PATH, "rb").read()
        self.assertEqual(struct.unpack("<I", sent[24:28])[0], 48000)
        self.assertEqual(len(self.pub), 1)

    def test_kill_switch_leaves_bytes_alone(self):
        L.PREEQ = False
        wav = L.make_chime()
        L.play_wav(wav)
        self.assertEqual(open(L.WAV_HOST_PATH, "rb").read(), wav)
        L.install_chime(wav)
        self.assertEqual(open(L.CHIME_HOST_PATH, "rb").read(), wav)

    def test_chime_goes_through_preeq(self):
        L.PREEQ = True
        wav = L.make_chime()
        url = L.install_chime(wav)
        sent = open(L.CHIME_HOST_PATH, "rb").read()
        self.assertEqual(struct.unpack("<I", sent[24:28])[0], 48000)
        self.assertIn(f"v={len(sent)}", url)       # cache-buster follows the file actually served


if __name__ == "__main__":
    unittest.main(verbosity=1)
