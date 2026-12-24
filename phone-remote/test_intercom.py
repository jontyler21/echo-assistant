"""Intercom tests: hold-to-speak from the camera view to the Echo's speaker.
Offline: a fake Echo for the core logic, and the real service in STUB mode for the HTTP rules.
Run:  python3 -I test_intercom.py"""
import array
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pr_core as core  # noqa: E402
import selftest  # noqa: E402  (its HTTP Client only)


def tone(secs, amp=0.3, f=300.0, rate=16000):
    return array.array("h", (int(32767 * amp * math.sin(2 * math.pi * f * i / rate))
                             for i in range(int(secs * rate)))).tobytes()


class FakeEcho:
    def __init__(self, level=4, state="idle", playing=False, vol_ok=True):
        self.level, self.state, self.playing, self.vol_ok = level, state, playing, vol_ok
        self.events = []
        self.mute_until = None
        self.fail_play = False

    def play(self, wav):
        if self.fail_play:
            raise OSError("mqtt down")
        self.events.append(("play", len(wav), self.level, self.mute_until))

    def cleanup(self, wav):
        self.events.append(("cleanup",))

    def volume_get(self):
        return self.level if self.vol_ok else None

    def volume_set(self, n):
        self.events.append(("vol", n))
        self.level = n
        return True

    def listener_state(self):
        return self.state

    def music_pause(self):
        if self.playing:
            self.playing = False
            self.events.append(("pause",))
            return True
        return False

    def music_resume(self):
        self.events.append(("resume",))
        self.playing = True

    def mute(self, until):
        self.mute_until = until
        self.events.append(("mute", until))

    def intercom(self, cap=8, sleep=None):
        return core.Intercom(self.play, self.cleanup, self.volume_get, self.volume_set, self.listener_state,
                             self.music_pause, self.music_resume, self.mute, cap=cap,
                             sleep=sleep or (lambda s: None), wall=lambda: 1000.0)


class Shape(unittest.TestCase):
    def test_levels_quiet_voice_and_caps_gain(self):
        out = array.array("h")
        out.frombytes(core.shape_pcm(tone(1.0, amp=0.02)))
        peak = max(abs(v) for v in out)
        self.assertLessEqual(peak, int(0.02 * 32767 * 6) + 2)           # gain capped at 6
        out.frombytes(b"")
        loud = array.array("h")
        loud.frombytes(core.shape_pcm(tone(1.0, amp=0.95)))
        self.assertLessEqual(max(abs(v) for v in loud), int(0.7 * 32767) + 2)   # never above 70 % FS

    def test_silent_clip_refused(self):
        with self.assertRaises(core.SilentClip):
            core.shape_pcm(bytes(32000))
        with self.assertRaises(core.SilentClip):
            core.shape_pcm(tone(1.0, amp=0.003))

    def test_fades_and_length(self):
        pcm = tone(1.0, amp=0.5)
        out = array.array("h")
        out.frombytes(core.shape_pcm(pcm))
        self.assertEqual(len(out) * 2, len(pcm))
        self.assertEqual(out[0], 0)
        self.assertLess(abs(out[-1]), 50)

    def test_wav_header_and_chime(self):
        os.environ["PR_INTERCOM_CHIME"] = "1"
        ic = FakeEcho().intercom()
        wav = ic.build(tone(1.0))
        self.assertEqual(wav[:4], b"RIFF")
        self.assertGreater(len(wav), 44 + 32000 + 6000)       # chime in front
        os.environ["PR_INTERCOM_CHIME"] = "0"
        self.assertEqual(len(ic.build(tone(1.0))), 44 + 32000)
        del os.environ["PR_INTERCOM_CHIME"]


class Flow(unittest.TestCase):
    def setUp(self):
        os.environ.pop("PR_INTERCOM_LEVEL", None)

    def test_plays_at_level_and_restores_volume(self):
        e = FakeEcho(level=3)
        code, out = e.intercom(cap=8).send(tone(2.0))
        self.assertEqual(code, 200, out)
        self.assertEqual(out["level"], 7)
        kinds = [x[0] for x in e.events]
        self.assertEqual(kinds, ["vol", "mute", "play", "vol", "cleanup"])
        self.assertEqual(e.events[0], ("vol", 7))
        self.assertEqual(e.events[-2], ("vol", 3))                    # put back
        play = e.events[2]
        self.assertEqual(play[2], 7)
        self.assertGreater(play[3], 1000.0 + 2.0)                       # mic muted past the clip's end

    def test_level_never_above_cap(self):
        os.environ["PR_INTERCOM_LEVEL"] = "15"
        e = FakeEcho(level=12)
        code, out = e.intercom(cap=8).send(tone(1.0))
        self.assertEqual(code, 200)
        self.assertEqual(e.events[0], ("vol", 8))                       # loud level lowered to the cap
        self.assertEqual(e.level, 12)                                   # then restored
        os.environ["PR_INTERCOM_LEVEL"] = "0"
        self.assertEqual(core.intercom_level(8), 1)

    def test_same_level_no_volume_change(self):
        e = FakeEcho(level=7)
        code, _ = e.intercom(cap=8).send(tone(1.0))
        self.assertEqual(code, 200)
        self.assertFalse([x for x in e.events if x[0] == "vol"])

    def test_unreadable_volume_left_alone(self):
        e = FakeEcho(vol_ok=False)
        code, _ = e.intercom().send(tone(1.0))
        self.assertEqual(code, 200)
        self.assertFalse([x for x in e.events if x[0] == "vol"])

    def test_music_paused_then_resumed_after_volume_restore(self):
        e = FakeEcho(level=5, playing=True)
        code, _ = e.intercom().send(tone(1.0))
        self.assertEqual(code, 200)
        kinds = [x[0] for x in e.events]
        self.assertEqual(kinds[0], "pause")
        self.assertEqual(kinds[-1], "resume")
        self.assertLess(kinds.index("play"), len(kinds) - 1)
        self.assertEqual(e.events[-3], ("vol", 5))                      # volume back before music resumes

    def test_refuses_while_listener_busy(self):
        for st in ("wake", "listening", "thinking", "speaking"):
            e = FakeEcho(state=st)
            code, out = e.intercom().send(tone(1.0))
            self.assertEqual(code, 409)
            self.assertIn("conversation", out["reply"])
            self.assertEqual(e.events, [])

    def test_bridge_down_still_plays(self):
        e = FakeEcho()

        def boom():
            raise OSError("down")
        e.listener_state = boom
        code, _ = e.intercom().send(tone(1.0))
        self.assertEqual(code, 200)

    def test_sizes(self):
        e = FakeEcho()
        ic = e.intercom()
        self.assertEqual(ic.send(tone(0.2))[0], 400)
        self.assertEqual(ic.send(tone(1.0) + b"\0")[0], 400)
        self.assertEqual(ic.send(bytes(core.INTERCOM_MAX_BYTES + 2))[0], 400)
        self.assertEqual(ic.send(bytes(32000))[0], 422)                 # silence
        self.assertEqual(ic.send(tone(20.0))[0], 200)                   # the full 20 s is fine
        self.assertEqual(e.events.count(("cleanup",)), 1)

    def test_one_at_a_time(self):
        gate = threading.Event()
        e = FakeEcho()
        ic = e.intercom(sleep=lambda s: gate.wait(5))
        res = {}
        t = threading.Thread(target=lambda: res.update(first=ic.send(tone(1.0))))
        t.start()
        for _ in range(100):
            if any(x[0] == "play" for x in e.events):
                break
            time.sleep(0.01)
        code, out = ic.send(tone(1.0))
        self.assertEqual(code, 409)
        self.assertIn("Still playing", out["reply"])
        gate.set()
        t.join(5)
        self.assertEqual(res["first"][0], 200)

    def test_play_failure_restores_and_unmutes(self):
        e = FakeEcho(level=2)
        e.fail_play = True
        code, _ = e.intercom().send(tone(1.0))
        self.assertEqual(code, 502)
        self.assertEqual(e.level, 2)
        self.assertEqual(e.mute_until, 0)
        self.assertNotIn(("cleanup",), e.events)

    def test_mute_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x", "intercom-mute")
            core.write_mute(1234.5, p)
            with open(p) as f:
                self.assertEqual(float(f.read()), 1234.5)


class Http(unittest.TestCase):
    """The real service in STUB mode (the fake Echo plays nothing, no device is touched)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pr-intercom-")
        cls.port = selftest.free_port()
        env = dict(os.environ, PR_CONF_DIR=os.path.join(cls.tmp, "conf"), PR_STATE_DIR=os.path.join(cls.tmp, "state"),
                   PR_PORT=str(cls.port), PR_STUB="1", PR_COOKIE_SECURE="0", PR_VOLUME_CAP="8",
                   PR_PUBLIC_ORIGIN="https://echo-host.example.ts.net:8443", PR_CAMERA_GRANT_TTL="30",
                   PR_INTERCOM_MUTE_FILE=os.path.join(cls.tmp, "mute"))
        py = [sys.executable, "-I", os.path.join(HERE, "phone_remote.py")]
        subprocess.run(py + ["init"], env=env, check=True, capture_output=True)
        with open(os.path.join(cls.tmp, "conf", "token")) as f:
            cls.token = f.read().strip()
        cls.srv = subprocess.Popen(py + ["serve"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.srv.terminate()
        out = cls.srv.communicate(timeout=5)[0].decode()
        assert cls.token not in out, "token in service output"
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def paired(self, xff="100.64.1.102"):
        c = selftest.Client(self.port, xff)
        st, _, _, _ = c.req("POST", "/api/pair", {"token": self.token})
        self.assertEqual(st, 200)
        return c

    def post_clip(self, c, pcm, grant=None, ctype="application/octet-stream", **kw):
        extra = {"X-Camera-Grant": grant} if grant else {}
        return c.req("POST", "/api/dog/intercom", body=pcm, ctype=ctype, extra=extra, **kw)

    def test_rules(self):
        clip = tone(1.0)
        anon = selftest.Client(self.port)
        self.assertEqual(self.post_clip(anon, clip)[0], 401)                    # not paired
        c = self.paired()
        self.assertEqual(self.post_clip(c, clip)[0], 403)                       # no camera grant
        self.assertEqual(self.post_clip(c, clip, grant="made-up")[0], 403)
        st, js, _, _ = c.req("POST", "/api/dog/camera/grant", {})
        self.assertEqual(st, 200)
        g = js["grant"]
        self.assertEqual(self.post_clip(c, clip, g, csrf=False)[0], 403)        # CSRF header required
        self.assertEqual(self.post_clip(c, clip, g, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post_clip(c, clip, g, ctype="audio/webm")[0], 415)
        other = self.paired("100.64.1.103")                                  # the grant belongs to one client
        self.assertEqual(self.post_clip(other, clip, g)[0], 403)
        st, js, _, _ = self.post_clip(c, clip, g)
        self.assertEqual(st, 200, js)
        self.assertEqual(js["reply"], "Played on the Echo.")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "mute")))
        st, js, _, _ = self.post_clip(c, bytes(32000), g)
        self.assertEqual(st, 422)
        self.assertEqual(self.post_clip(c, bytes(core.INTERCOM_MAX_BYTES + 2), g)[0], 413)
        codes = [self.post_clip(c, clip, g)[0] for _ in range(4)]
        self.assertIn(429, codes)                                               # rate limit


if __name__ == "__main__":
    unittest.main(verbosity=1)
