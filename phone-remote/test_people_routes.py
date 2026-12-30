#!/usr/bin/env python3
"""Tests for the People tab's routes: /api/people proxy, /api/map/<file> with Range, the CSP addition and the page ETag.
A real Handler on 127.0.0.1 with a fake app and a stub people service; no network beyond loopback.
Run: python3 -I -B test_people_routes.py"""
import gzip
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TMP_STATE = tempfile.mkdtemp(prefix="pr-test-state-")
os.environ["PR_STATE_DIR"] = _TMP_STATE          # never write the real audit log

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import phone_remote as pr  # noqa: E402
import pr_core as core  # noqa: E402

PAGE = b"<!doctype html><html><body>people page</body></html>"
MEMBERS = {"members": [{"key": "phone_a", "name": "Sam", "lat": 40.0, "lon": 10.0}]}


class People(BaseHTTPRequestHandler):
    """Stub of the people service (Task 3): GET /members, GET /trail?member=&day=."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        People.seen.append(self.path)
        if self.path == "/members":
            body = json.dumps(MEMBERS).encode()
        elif self.path.startswith("/trail?"):
            body = json.dumps({"points": [[40.0, 10.0, 12.5]], "path": self.path}).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(shutil.rmtree, _TMP_STATE, True)
        cls.map = tempfile.mkdtemp(prefix="pr-map-")
        cls.addClassCleanup(shutil.rmtree, cls.map, True)
        cls.pm = bytes(range(256)) * 8                  # 2048 bytes
        files = {"area.pmtiles": cls.pm, "area.pmtiles.bak": b"old", "MANIFEST.txt": b"m",
                 "glyphs/Noto Sans Regular/0-255.pbf": b"\x0aglyph", "glyphs/Noto Sans Bold/0-255.pbf": b"bold",
                 "sprites/v4/dark.json": b'{"a":1}', "sprites/v4/dark@2x.png": b"\x89PNG2x"}
        for rel, data in files.items():
            p = os.path.join(cls.map, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        cls.outside = os.path.join(os.path.dirname(cls.map), "x")
        cls.old_map, cls.old_people = pr.MAP_DIR, pr.PEOPLE
        pr.MAP_DIR = cls.map
        cls.addClassCleanup(setattr, pr, "MAP_DIR", cls.old_map)
        cls.addClassCleanup(setattr, pr, "PEOPLE", cls.old_people)

        cls.ppl = ThreadingHTTPServer(("127.0.0.1", 0), People)
        threading.Thread(target=cls.ppl.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.ppl.server_close)
        cls.addClassCleanup(cls.ppl.shutdown)
        pr.PEOPLE = "http://127.0.0.1:%d" % cls.ppl.server_address[1]

        cls.auth = core.Auth("x" * 43)
        cls.cookie = cls.auth.make_cookie()
        _, csp = pr.load_page()
        app = types.SimpleNamespace(auth=cls.auth, rl=types.SimpleNamespace(allow=lambda c, k: True, fail=lambda c: None),
                                    hosts=set(), origins=set(), html=PAGE, html_gz=gzip.compress(PAGE), csp=csp,
                                    etag='"' + hashlib.sha256(PAGE).hexdigest() + '"', b=None, ptz=None)
        cls.app = app
        H = type("H", (pr.Handler,), {"app": app})
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        app.hosts.add("127.0.0.1:%d" % cls.port)
        app.origins.add("http://127.0.0.1:%d" % cls.port)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.srv.server_close)
        cls.addClassCleanup(cls.srv.shutdown)

    def setUp(self):
        People.seen.clear()

    def req(self, path, login=True, method="GET", extra=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": "127.0.0.1:%d" % self.port}
        if login:
            h["Cookie"] = "pr_s=" + self.cookie
        h.update(extra or {})
        c.request(method, path, headers=h)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, dict(r.getheaders()), body

    def test_people_requires_login(self):
        for p in ("/api/people", "/api/people/trail?member=phone_a&day=2026-12-17", "/api/map/area.pmtiles",
                  "/api/map/sprites/v4/dark.json"):
            st, _, body = self.req(p, login=False)
            self.assertEqual((st, json.loads(body)), (401, {"error": "pair first"}), p)
        self.assertEqual(People.seen, [])

    def test_people_members_pass_through(self):
        st, h, body = self.req("/api/people")
        self.assertEqual((st, json.loads(body)), (200, MEMBERS))
        self.assertEqual((h["Content-Type"], h["Cache-Control"]), ("application/json", "no-store"))
        self.assertEqual(People.seen, ["/members"])

    def test_people_service_down(self):
        s = __import__("socket").socket()
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
        s.close()                                        # nothing listens there
        pr.PEOPLE = "http://127.0.0.1:%d" % dead
        try:
            for p in ("/api/people", "/api/people/trail?member=phone_a&day=2026-12-17"):
                st, _, body = self.req(p)
                self.assertEqual((st, json.loads(body)), (502, {"error": "people service down"}), p)
        finally:
            pr.PEOPLE = "http://127.0.0.1:%d" % self.ppl.server_address[1]

    def test_places_ha_override_only_in_stub(self):
        # M3: PR_PLACES_HA_URL is honoured only in STUB mode; outside it the HA token never goes to another host
        env = dict(os.environ, PR_PLACES_HA_URL="http://198.51.100.7:8123", PR_STATE_DIR=_TMP_STATE)
        code = "import sys; sys.path.insert(0, sys.argv[1]); import phone_remote as pr, pr_home; print(pr.PLACES_HA, pr_home.HA_URL)"
        for stub, want in (("", None), ("1", "http://198.51.100.7:8123")):
            env["PR_STUB"] = stub
            out = subprocess.run([sys.executable, "-I", "-B", "-c", code, HERE], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr[-500:])
            places, ha = out.stdout.split()
            self.assertEqual(places, want or ha)

    def test_trail_param_validation(self):
        bad = ("", "?member=phone_a", "?day=2026-12-17", "?member=Pixel&day=2026-12-17", "?member=a%2Fb&day=2026-12-17",
               "?member=" + "a" * 65 + "&day=2026-12-17", "?member=a%20b&day=2026-12-17", "?member=phone_a&day=2026-1-17",
               "?member=phone_a&day=17-12-2026", "?member=phone_a&day=2026-12-17%0A", "?member=phone_a%0A&day=2026-12-17",
               "?member=phone_a&day=%D9%A2026-12-17")
        for qs in bad:
            st, _, body = self.req("/api/people/trail" + qs)
            self.assertEqual(st, 400, qs)
        self.assertEqual(People.seen, [])                # the service was never called
        st, _, body = self.req("/api/people/trail?member=phone_a&day=2026-12-17")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["points"], [[40.0, 10.0, 12.5]])
        self.assertEqual(People.seen, ["/trail?member=phone_a&day=2026-12-17"])
        st, _, _ = self.req("/api/people/trail?member=" + "a" * 64 + "&day=2026-12-17")
        self.assertEqual(st, 200)

    def test_map_path_whitelist(self):
        for rel in ("../x", "glyphs/../../etc/passwd", "area.pmtiles.bak", "%2e%2e/x", "glyphs/%2e%2e/%2e%2e/x",
                    "glyphs/Noto%20Sans%20Regular/..%2f..%2f..%2fx", "glyphs%5cNoto%20Sans%20Regular%5c0-255.pbf",
                    "area.pmtiles%00", "MANIFEST.txt", "glyphs/Noto%20Sans%20Bold/0-255.pbf",
                    "glyphs/Noto%2520Sans%2520Regular/0-255.pbf", "sprites/v4/light.json", "sprites/v4/dark.json/",
                    "/area.pmtiles", "", "AREA.pmtiles", "area.pmtiles%0A"):
            st, _, body = self.req("/api/map/" + rel)
            self.assertEqual(st, 404, rel)
            self.assertNotEqual(body, self.pm)

    def test_map_files_and_types(self):
        for rel, ctype, data in (("area.pmtiles", "application/octet-stream", self.pm),
                                 ("glyphs/Noto%20Sans%20Regular/0-255.pbf", "application/x-protobuf", b"\x0aglyph"),
                                 ("sprites/v4/dark.json", "application/json", b'{"a":1}'),
                                 ("sprites/v4/dark@2x.png", "image/png", b"\x89PNG2x")):
            st, h, body = self.req("/api/map/" + rel)
            self.assertEqual((st, h["Content-Type"], body), (200, ctype, data), rel)
            self.assertEqual(h["Cache-Control"], "private, max-age=86400")
            self.assertEqual((h["Accept-Ranges"], h["X-Content-Type-Options"]), ("bytes", "nosniff"))
            self.assertEqual(h["Content-Security-Policy"], "default-src 'none'; frame-ancestors 'none'")
        st, _, _ = self.req("/api/map/glyphs/Noto%20Sans%20Medium/0-255.pbf")      # whitelisted name, no such file
        self.assertEqual(st, 404)

    def test_map_range(self):
        st, h, body = self.req("/api/map/area.pmtiles", extra={"Range": "bytes=0-15"})
        self.assertEqual((st, len(body), body, h["Content-Range"], h["Content-Length"]),
                         (206, 16, self.pm[:16], "bytes 0-15/2048", "16"))
        st, h, body = self.req("/api/map/area.pmtiles", extra={"Range": "bytes=2040-"})
        self.assertEqual((st, body, h["Content-Range"]), (206, self.pm[2040:], "bytes 2040-2047/2048"))
        st, h, _ = self.req("/api/map/area.pmtiles", extra={"Range": "bytes=4096-5000"})
        self.assertEqual((st, h["Content-Range"]), (416, "bytes */2048"))

    def test_map_has_its_own_rate_bucket(self):
        self.assertEqual(core.RateLimiter.LIMITS["map"], (600, 60.0))
        old = self.app.rl
        self.app.rl = core.RateLimiter()                 # the real limiter; every request here comes from 127.0.0.1
        try:
            codes = [self.req("/api/map/sprites/v4/dark.json")[0] for _ in range(300)]
            self.assertEqual(set(codes), {200})          # a map load's burst of tile reads is not throttled
            codes = [self.req("/api/people")[0] for _ in range(300)]
            self.assertEqual(codes[:60], [200] * 60)     # the map reads did not use up the "api" bucket
            self.assertIn(429, codes)                    # but the rest of the API keeps its limit
        finally:
            self.app.rl = old

    def test_csp_has_worker_blob(self):
        _, csp = pr.load_page()
        self.assertIn("worker-src blob:; child-src blob:", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe", csp)
        st, h, _ = self.req("/", login=False)
        self.assertEqual(st, 200)
        self.assertIn("worker-src blob:", h["Content-Security-Policy"])

    def test_page_etag_304(self):
        etag = '"' + hashlib.sha256(PAGE).hexdigest() + '"'
        st, h, body = self.req("/", login=False)
        self.assertEqual((st, h["ETag"], body, h["Cache-Control"]), (200, etag, PAGE, "no-cache"))
        for inm in (etag, "W/" + etag, '"other", ' + etag):
            st, h, body = self.req("/", login=False, extra={"If-None-Match": inm})
            self.assertEqual((st, h["ETag"], body, h["Cache-Control"]), (304, etag, b"", "no-cache"), inm)
            self.assertNotIn("Content-Length", h)
        st, h, body = self.req("/", login=False, extra={"If-None-Match": '"stale"'})
        self.assertEqual((st, body), (200, PAGE))
        self.assertNotIn("Content-Encoding", h)
        for p in ("/api/me", "/healthz", "/api/people"):       # every other route keeps no-store
            st, h, _ = self.req(p)
            self.assertEqual((st, h["Cache-Control"]), (200, "no-store"), p)
        self.assertEqual(self.req("/api/people", login=False)[1]["Cache-Control"], "no-store")

    def test_page_gzip(self):
        etag = '"' + hashlib.sha256(PAGE).hexdigest() + '"'
        for accept in ("gzip, deflate, br, zstd", "br;q=1.0, GZIP;q=0.5", "gzip;q=0.001"):
            st, h, body = self.req("/", login=False, extra={"Accept-Encoding": accept})
            self.assertEqual((st, h["Content-Encoding"], h["Vary"], h["Cache-Control"], h["Content-Type"]),
                             (200, "gzip", "Accept-Encoding", "no-cache", "text/html; charset=utf-8"), accept)
            self.assertEqual((h["ETag"], h["Content-Length"], gzip.decompress(body)), ("W/" + etag, str(len(body)), PAGE), accept)
            self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        st, again, body = self.req("/", login=False, extra={"Accept-Encoding": "gzip", "If-None-Match": h["ETag"]})
        self.assertEqual((st, again["Vary"], body), (304, "Accept-Encoding", b""))
        for accept in ("", "identity", "br", "gzip;q=0", "gzip; q=0.000", "x-gzipped"):       # not asked for: the page as it is
            st, h, body = self.req("/", login=False, extra={"Accept-Encoding": accept})
            self.assertEqual((st, h["ETag"], h["Vary"], body), (200, etag, "Accept-Encoding", PAGE), accept)
            self.assertNotIn("Content-Encoding", h)
        self.assertNotIn("Content-Encoding", self.req("/api/people", extra={"Accept-Encoding": "gzip"})[1])


HOME = {"id": "home", "name": "Home", "lat": 50.0, "lon": 10.0, "radius": 100, "editable": False}
SCHOOL_Z = {"id": "school", "name": "School", "latitude": 50.5, "longitude": 10.5, "radius": 120, "icon": "mdi:map-marker", "passive": False}
SCHOOL = {"id": "school", "name": "School", "lat": 50.5, "lon": 10.5, "radius": 120, "editable": True}


class Places(unittest.TestCase):
    """Places = HA zones. Home Assistant is never called: pr_ha.zone_* , home_place and the token are replaced."""

    @classmethod
    def setUpClass(cls):
        Routes.setUpClass.__func__(cls)

    def setUp(self):
        self.calls, self.audits = [], []
        self.zones = [dict(SCHOOL_Z)]

        def forbidden(*a, **k):
            raise AssertionError("real Home Assistant call")
        self.saved = (pr.pr_ha.zone_list, pr.pr_ha.zone_create, pr.pr_ha.zone_delete, pr.home_place, pr.pr_home.ha_token, pr.audit)
        pr.pr_ha.zone_list = lambda tok, **k: (self.calls.append(("list", tok)), list(self.zones))[1]
        pr.pr_ha.zone_create = lambda tok, name, lat, lon, radius, **k: (
            self.calls.append(("create", name, lat, lon, radius)),
            {"id": "gym", "name": name, "latitude": lat, "longitude": lon, "radius": radius, "icon": "mdi:map-marker", "passive": False})[1]
        pr.pr_ha.zone_delete = lambda tok, zid, **k: self.calls.append(("delete", zid))
        pr.home_place = lambda: dict(HOME)
        pr.pr_home.ha_token = lambda: "TOK"
        pr.audit = lambda client, action, ok=True, detail="", user="": self.audits.append((action, ok, detail))
        self.addCleanup(self.restore)

    def restore(self):
        (pr.pr_ha.zone_list, pr.pr_ha.zone_create, pr.pr_ha.zone_delete, pr.home_place, pr.pr_home.ha_token, pr.audit) = self.saved

    def post(self, path, body, login=True, csrf=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": "127.0.0.1:%d" % self.port, "Origin": "http://127.0.0.1:%d" % self.port, "Content-Type": "application/json"}
        if login:
            h["Cookie"] = "pr_s=" + self.cookie
        if csrf:
            h["X-Phone-Remote"] = "1"
        raw = body if isinstance(body, bytes) else json.dumps(body, allow_nan=True).encode()
        c.request("POST", path, body=raw, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data or b"{}")

    req = Routes.req

    def test_places_list_has_home_first_and_zones(self):
        st, h, body = self.req("/api/people/places")
        self.assertEqual((st, json.loads(body)), (200, {"places": [HOME, SCHOOL]}))
        self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(self.calls, [("list", "TOK")])

    def test_places_list_unreachable_ha_is_502(self):
        def boom(tok, **k):
            raise pr.pr_ha.WSError("down")
        pr.pr_ha.zone_list = boom
        st, _, body = self.req("/api/people/places")
        self.assertEqual((st, json.loads(body)), (502, {"error": "home assistant down"}))

    def test_places_require_login_and_csrf(self):
        st, _, body = self.req("/api/people/places", login=False)
        self.assertEqual((st, json.loads(body)), (401, {"error": "pair first"}))
        good = {"name": "Gym", "lat": 50.1, "lon": 10.1, "radius": 100}
        for path, b in (("/api/people/places", good), ("/api/people/places/delete", {"id": "school"})):
            self.assertEqual(self.post(path, b, csrf=False)[0], 403, path)
            self.assertEqual(self.post(path, b, login=False)[0], 401, path)
        self.assertEqual(self.calls, [])

    def test_places_add(self):
        st, out = self.post("/api/people/places", {"name": "  Gym ", "lat": 50.1, "lon": 10.1, "radius": 75})
        self.assertEqual((st, out), (200, {"id": "gym", "name": "Gym", "lat": 50.1, "lon": 10.1, "radius": 75, "editable": True}))
        self.assertEqual(self.calls, [("create", "Gym", 50.1, 10.1, 75)])
        self.assertEqual(self.audits, [("people place add", True, "Gym")])
        for r in (50, 1000):
            self.assertEqual(self.post("/api/people/places", {"name": "A", "lat": 0, "lon": 0, "radius": r})[0], 200, r)

    def test_places_validation(self):
        ok = {"name": "Gym", "lat": 50.1, "lon": 10.1, "radius": 100}
        bad = [dict(ok, radius=20), dict(ok, radius=5000), dict(ok, radius=49), dict(ok, radius=1001), dict(ok, radius=100.5),
               dict(ok, radius="100"), dict(ok, radius=True), dict(ok, name=""), dict(ok, name="   "), dict(ok, name="x" * 41),
               dict(ok, name="a\nb"), dict(ok, name="a\x00b"), dict(ok, name=7), dict(ok, lat=float("nan")), dict(ok, lon=float("nan")),
               dict(ok, lat=float("inf")), dict(ok, lon=float("-inf")), dict(ok, lat=91), dict(ok, lon=181), dict(ok, lat="30"),
               dict(ok, lat=True), {k: v for k, v in ok.items() if k != "name"}, {k: v for k, v in ok.items() if k != "radius"}]
        for b in bad:
            st, out = self.post("/api/people/places", b)
            self.assertEqual(st, 400, b)
        self.assertEqual(self.post("/api/people/places", b"not json")[0], 400)
        self.assertEqual(self.post("/api/people/places", b"[1]")[0], 400)
        self.assertEqual(self.calls, [])                 # nothing was sent to Home Assistant
        self.assertEqual(self.post("/api/people/places", dict(ok, name="x" * 40))[0], 200)

    def test_places_delete(self):
        st, out = self.post("/api/people/places/delete", {"id": "school"})
        self.assertEqual((st, out), (200, {"ok": True}))
        self.assertEqual(self.calls, [("list", "TOK"), ("delete", "school")])
        self.assertEqual(self.audits, [("people place delete", True, "school")])

    def test_home_not_deletable(self):
        st, _ = self.post("/api/people/places/delete", {"id": "home"})
        self.assertEqual(st, 400)
        self.assertNotIn(("delete", "home"), self.calls)
        self.assertEqual([c for c in self.calls if c[0] == "delete"], [])

    def test_delete_only_ids_from_zone_list(self):
        for b in ({"id": "zone.school"}, {"id": "nope"}, {"id": ""}, {"id": 5}, {}, {"id": ["school"]}):
            st, _ = self.post("/api/people/places/delete", b)
            self.assertIn(st, (400, 404), b)
        self.assertEqual([c for c in self.calls if c[0] == "delete"], [])

    def test_delete_refused_by_ha_is_502(self):
        def refuse(tok, zid, **k):
            raise pr.pr_ha.WSError("refused")
        pr.pr_ha.zone_delete = refuse
        st, out = self.post("/api/people/places/delete", {"id": "school"})
        self.assertEqual((st, out), (502, {"error": "home assistant refused"}))
        self.assertEqual(self.audits[-1][:2], ("people place delete", False))


class ClipStillMp4(unittest.TestCase):
    def test_send_clip_uses_send_file_range_with_mp4_and_no_store(self):
        got = []
        h = types.SimpleNamespace()
        old = pr.Handler.send_file_range
        pr.Handler.send_file_range = lambda self, path, ctype, cache="no-store": got.append((path, ctype, cache))
        try:
            pr.Handler.send_clip(h, "/x/clip.mp4")
        finally:
            pr.Handler.send_file_range = old
        self.assertEqual(got, [("/x/clip.mp4", "video/mp4", "no-store")])


if __name__ == "__main__":
    unittest.main()
