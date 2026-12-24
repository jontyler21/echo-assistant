#!/usr/bin/env python3
"""Tests for the Dog tab's clip list and player route, and the privacy and follow switches. Run: python3 test_clips.py"""
import io
import json
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import phone_remote as pr  # noqa: E402
import pr_core as core  # noqa: E402


class Names(unittest.TestCase):
    def test_only_real_clip_names_are_served(self):
        ok = ("2026-12-13/101500-pet.mp4", "2026-12-13/000001-person.mp4", "2026-12-17/131500-bark.mp4")
        bad = ("../etc/passwd", "2026-12-13/101500-pet.part", "2026-12-13/../x.mp4", "2026-12-13/101500-dog.mp4", "2026-12-13/101500-bark.part", "/2026-12-13/101500-pet.mp4",
               "2026-12-13/101500-pet.mp4/extra", "2026-12-1/101500-pet.mp4", "101500-pet.mp4")
        for n in ok:
            self.assertTrue(pr.CLIP_NAME.fullmatch(n), n)
        for n in bad:
            self.assertFalse(pr.CLIP_NAME.fullmatch(n), n)


class Listing(unittest.TestCase):
    def test_newest_first_and_only_finished_clips(self):
        with tempfile.TemporaryDirectory() as d:
            old = pr.CLIPS_DIR
            pr.CLIPS_DIR = d
            self.addCleanup(lambda: setattr(pr, "CLIPS_DIR", old))
            for day, name, size in (("2026-12-12", "090000-pet.mp4", 10), ("2026-12-13", "100000-person.mp4", 20), ("2026-12-13", "110000-pet.mp4", 30),
                                    ("2026-12-13", "120000-pet.part", 5), ("2026-12-13", "notes.txt", 5)):
                os.makedirs(os.path.join(d, day), exist_ok=True)
                with open(os.path.join(d, day, name), "wb") as f:
                    f.write(b"x" * size)
            got = pr.list_clips()
            self.assertEqual([c["name"] for c in got], ["2026-12-13/110000-pet.mp4", "2026-12-13/100000-person.mp4", "2026-12-12/090000-pet.mp4"])
            self.assertEqual((got[0]["kind"], got[0]["size"]), ("pet", 30))
            self.assertEqual(len(pr.list_clips(limit=2)), 2)
            pr.CLIPS_DIR = os.path.join(d, "missing")
            self.assertEqual(pr.list_clips(), [])


class Player(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = os.path.join(t.name, "clip.mp4")
        with open(self.path, "wb") as f:
            f.write(bytes(range(256)) * 4)                     # 1024 bytes
        self.sent = []
        h = types.SimpleNamespace(command="GET", headers={}, wfile=io.BytesIO())
        h.send_response = lambda code: self.sent.append(("code", code))
        h.send_header = lambda k, v: self.sent.append((k, v))
        h.end_headers = lambda: None
        h.deny = lambda code, why: self.sent.append(("deny", code, why))
        self.h = h

    def get(self, rng=None):
        self.sent.clear()
        self.h.wfile = io.BytesIO()
        self.h.headers = {"Range": rng} if rng else {}
        pr.Handler.send_clip(self.h, self.path)
        return dict(x for x in self.sent if len(x) == 2), self.h.wfile.getvalue()

    def test_whole_file(self):
        hdr, body = self.get()
        self.assertEqual((hdr["code"], hdr["Content-Length"], hdr["Accept-Ranges"], hdr["Content-Type"]), (200, "1024", "bytes", "video/mp4"))
        self.assertEqual(len(body), 1024)

    def test_ranges(self):
        hdr, body = self.get("bytes=100-199")
        self.assertEqual((hdr["code"], hdr["Content-Range"], len(body)), (206, "bytes 100-199/1024", 100))
        self.assertEqual(body, (bytes(range(256)) * 4)[100:200])
        hdr, body = self.get("bytes=1000-")
        self.assertEqual((hdr["code"], hdr["Content-Range"], len(body)), (206, "bytes 1000-1023/1024", 24))
        hdr, body = self.get("bytes=-10")
        self.assertEqual((hdr["Content-Range"], len(body)), ("bytes 1014-1023/1024", 10))
        hdr, body = self.get("bytes=0-99999")
        self.assertEqual((hdr["Content-Range"], len(body)), ("bytes 0-1023/1024", 1024))

    def test_bad_ranges_and_a_missing_file(self):
        hdr, body = self.get("bytes=5000-6000")
        self.assertEqual((hdr["code"], hdr["Content-Range"], body), (416, "bytes */1024", b""))
        hdr, body = self.get("bytes=300-100")
        self.assertEqual(hdr["code"], 416)
        hdr, body = self.get("garbage")
        self.assertEqual(hdr["code"], 200)                       # an unreadable Range is ignored: the whole file
        self.path = self.path + ".gone"
        self.get()
        self.assertEqual(self.sent[0], ("deny", 404, "not found"))


class Switches(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.states = {"privacy_mode": "off", "auto_tracking": "on"}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def ha(path, data=None, timeout=15):
            self.calls.append((path, data))
            key = path.rsplit("_", 2)
            for k, v in self.states.items():
                if path.endswith(k):
                    return Resp(json.dumps({"state": v}).encode())
            return Resp(b"{}")
        self.old = pr.ReolinkBackends._ha
        pr.ReolinkBackends._ha = staticmethod(ha)
        self.addCleanup(lambda: setattr(pr.ReolinkBackends, "_ha", self.old))
        self.b = pr.ReolinkBackends()

    def test_read_and_set(self):
        self.assertEqual(self.b.switches_get(), {"privacy": False, "follow": True})
        self.b.switch_set("privacy", True)
        self.assertEqual(self.calls[-1], ("/api/services/switch/turn_on", {"entity_id": "switch.camera_1_privacy_mode"}))
        self.b.switch_set("follow", False)
        self.assertEqual(self.calls[-1], ("/api/services/switch/turn_off", {"entity_id": "switch.camera_1_auto_tracking"}))
        with self.assertRaises(ValueError):
            self.b.switch_set("siren", True)

    def test_status_and_pause_go_to_the_dog_camera_service(self):
        seen = []
        old = pr.http_json
        pr.http_json = lambda url, payload=None, timeout=5.0: seen.append((url, payload)) or {"paused": False}
        self.addCleanup(lambda: setattr(pr, "http_json", old))
        self.assertEqual(self.b.dog_status(), {"paused": False})
        self.b.dog_switch(False)
        self.assertEqual(seen, [("http://127.0.0.1:5191/status", None), ("http://127.0.0.1:5191/watch", {"on": False})])
        pr.http_json = lambda *a, **k: (_ for _ in ()).throw(OSError("down"))
        self.assertIsNone(self.b.dog_status())                  # the service is down: the tab says so, nothing raises

    def test_the_echo_backend_has_none_of_this(self):
        self.assertFalse(pr.Backends.switches_supported)


class SwitchRoute(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.g = core.CameraGrants(ttl=90, clock=lambda: self.t[0])
        self.tok = self.g.issue("c1")
        self.out = self.denied = None
        self.set = []
        outer = self

        class B:
            switches_supported = True

            def switch_set(self, name, on):
                if name not in ("privacy", "follow"):
                    raise ValueError(name)
                outer.set.append((name, on))
        h = types.SimpleNamespace()
        h.app = types.SimpleNamespace(cam=self.g, b=B(), rl=core.RateLimiter(clock=lambda: self.t[0]))
        h.headers = {core.CAMERA_HEADER: self.tok}
        h.client, h.user = (lambda: "c1"), (lambda: "u")
        h.deny = lambda code, why: setattr(self, "denied", (code, why))
        h.send = lambda code, body=b"", *a, **k: setattr(self, "out", (code, body))
        self.body = {}
        h.json_body = lambda: self.body
        self.h = h

    def call(self, body):
        self.body, self.denied, self.out = body, None, None
        pr.Handler.switch_post(self.h)

    def test_needs_a_grant_and_a_known_switch(self):
        self.call({"name": "privacy", "on": True})
        self.assertEqual((self.set, self.out[0]), ([("privacy", True)], 200))
        self.call({"name": "siren", "on": True})
        self.assertEqual(self.denied, (400, "unknown switch"))
        self.call({"name": "privacy", "on": "yes"})
        self.assertEqual(self.denied, (400, "bad body"))
        self.h.headers = {}
        self.call({"name": "follow", "on": True})
        self.assertEqual(self.denied, (403, "camera not confirmed"))
        self.assertEqual(self.set, [("privacy", True)])


if __name__ == "__main__":
    unittest.main()
