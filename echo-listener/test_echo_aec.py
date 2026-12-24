"""Unit tests for echo_aec.py (stdlib only, like the listener). Run:
    python3 -m unittest /opt/echo-assistant/barge-in/test_echo_aec.py -v
"""
import array
import math
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_aec  # noqa: E402

RATE = 16000


def noise(n, amp, seed):
    r = random.Random(seed)
    return [r.gauss(0, amp) for _ in range(n)]


def to_bytes(x):
    return array.array("h", (max(-32768, min(32767, int(round(v)))) for v in x)).tobytes()


def rms_bytes(b):
    a = array.array("h", b)
    return math.sqrt(sum(v * v for v in a) / max(len(a), 1))


def echo_of(ref, taps=((40, 0.6), (55, -0.3), (90, 0.15), (200, 0.05))):
    out = [0.0] * len(ref)
    for d, g in taps:
        for i in range(d, len(ref)):
            out[i] += g * ref[i - d]
    return out


def run(aec, mic, ref, chunk=1280):
    out = bytearray()
    for i in range(0, len(mic), chunk):
        out += aec.process(to_bytes(mic[i:i + chunk]), to_bytes(ref[i:i + chunk]))
    return bytes(out)


class SplitAndBuffering(unittest.TestCase):
    def test_split_stereo(self):
        st = array.array("h", [1, -1, 2, -2, 3, -3]).tobytes()
        l, r = echo_aec.split_stereo(st)
        self.assertEqual(array.array("h", l).tolist(), [1, 2, 3])
        self.assertEqual(array.array("h", r).tolist(), [-1, -2, -3])

    def test_passthrough_buffers_partial_frames(self):
        a = echo_aec.EchoCanceller.create("off")
        x = to_bytes(noise(250, 1000, 1))
        out = a.process(x, bytes(len(x)))
        self.assertEqual(len(out), 160 * 2)          # one full frame out, 90 samples held
        out2 = a.process(to_bytes(noise(70, 1000, 2)), bytes(140))
        self.assertEqual(len(out2), 160 * 2)
        self.assertEqual(out, x[:320])

    def test_length_mismatch_rejected(self):
        a = echo_aec.EchoCanceller.create("off")
        with self.assertRaises(ValueError):
            a.process(b"\0" * 320, b"\0" * 318)

    def test_stereo_interface_matches_split(self):
        mic = noise(1280, 800, 3); ref = noise(1280, 800, 4)
        st = array.array("h")
        for m, r in zip(array.array("h", to_bytes(mic)), array.array("h", to_bytes(ref))):
            st.extend((m, r))
        a = echo_aec.EchoCanceller.create("off")
        self.assertEqual(a.process_stereo(st.tobytes()), to_bytes(mic))

    def test_unknown_backend(self):
        with self.assertRaises(ValueError):
            echo_aec.EchoCanceller.create("nope")


class Cancellation(unittest.TestCase):
    """A white-noise 'music' reference through a fixed echo path (40-sample lead, like the
    Echo's FPGA) must be cancelled; near-end speech-like signal must survive."""
    N = RATE * 6

    def _check(self, backend, min_erle_db):
        ref = noise(self.N, 2000, 10)
        echo = echo_of(ref)
        floor = noise(self.N, 30, 11)
        mic = [e + f for e, f in zip(echo, floor)]
        a = echo_aec.EchoCanceller.create(backend)
        out = run(a, mic, ref)
        tail_in = to_bytes(mic[RATE * 4:]); tail_out = out[RATE * 4 * 2:]
        erle = 20 * math.log10(rms_bytes(tail_in) / max(rms_bytes(tail_out), 1e-3))
        self.assertGreater(erle, min_erle_db, f"{backend} ERLE {erle:.1f} dB")
        a.close()
        return erle

    def test_speex_cancels(self):
        self._check("speex", 15)

    def test_aec3_cancels(self):
        if not os.path.exists(os.path.join(echo_aec.HERE, "aec3", "libaec3shim.so")):
            self.skipTest("aec3 shim not built")
        self._check("aec3", 15)

    def test_silent_reference_keeps_near_end(self):
        """No playback (ref all zero): speech must pass at nearly full level (speex)."""
        r = random.Random(5)
        near = [3000 * math.sin(2 * math.pi * 300 * i / RATE) * (1 + 0.5 * math.sin(2 * math.pi * 3 * i / RATE))
                + r.gauss(0, 100) for i in range(RATE * 3)]
        a = echo_aec.EchoCanceller.create("speex")
        out = run(a, near, [0.0] * len(near))
        loss = 20 * math.log10(rms_bytes(to_bytes(near[RATE:])) / rms_bytes(out[RATE * 2:]))
        self.assertLess(loss, 1.5, f"near-end loss {loss:.1f} dB with silent reference")

    def test_double_talk_keeps_near_end_speex(self):
        """Echo + near-end tone: after convergence, the near-end tone must survive (> -4 dB)."""
        ref = noise(self.N, 2000, 20)
        echo = echo_of(ref)
        near = [0.0] * self.N
        for i in range(RATE * 4, self.N):
            near[i] = 2500 * math.sin(2 * math.pi * 440 * i / RATE)
        mic = [e + n for e, n in zip(echo, near)]
        a = echo_aec.EchoCanceller.create("speex")
        out = array.array("h", run(a, mic, ref))
        seg = out[RATE * 4 + 1600: self.N]
        # project the output on the near-end tone
        w = 2 * math.pi * 440 / RATE
        cs = sum(v * math.sin(w * k) for k, v in enumerate(seg))
        cc = sum(v * math.cos(w * k) for k, v in enumerate(seg))
        amp = 2 * math.hypot(cs, cc) / len(seg)      # tone amplitude, any phase
        self.assertGreater(20 * math.log10(max(amp, 1) / 2500), -4.0, f"near-end tone amp {amp:.0f}")

    def test_fallback_to_speex_when_shim_missing(self):
        old = os.environ.get("ECHO_AEC3_LIB")
        os.environ["ECHO_AEC3_LIB"] = "/nonexistent/libaec3shim.so"
        try:
            a = echo_aec.EchoCanceller.create("aec3")
            self.assertEqual(a.name, "speex")
        finally:
            if old is None:
                del os.environ["ECHO_AEC3_LIB"]
            else:
                os.environ["ECHO_AEC3_LIB"] = old


if __name__ == "__main__":
    unittest.main()
