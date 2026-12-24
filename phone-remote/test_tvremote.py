"""TV tab tests: whitelist, key mapping, errors, the onn YouTube TV lock, and the real service
(STUB back ends) against a fake Home Assistant: auth, CSRF, rate limit, no audit rows, token never printed.
No network beyond 127.0.0.1, no TV touched.  Run:  python3 -I test_tvremote.py"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
LISTENER = "/opt/echo-assistant/echo-listener"
sys.path.insert(0, HERE)
sys.path.insert(1, LISTENER)
import pr_tv  # noqa: E402
import selftest  # noqa: E402
import echo_tv  # noqa: E402

FAKE_TOKEN = "fake-ha-token-" + "q" * 30


class FakeHA:
    """Object form for unit tests: records service calls, serves states, can fail."""

    def __init__(self, states=None, fail=None):
        self.calls, self.states, self.fail = [], states or {}, fail

    def service(self, domain, service, data, response=False):
        if self.fail:
            raise self.fail
        self.calls.append((domain, service, data))
        if data.get("command") == "DPAD_CENTER" and data.get("entity_id") == pr_tv.TVS["onn"]["remote"]:
            self.states[pr_tv.TVS["onn"]["remote"]] = {"state": "on", "attributes": {"current_activity": echo_tv.YT_APP}}
        return []

    def state(self, entity):
        if self.fail:
            raise self.fail
        return self.states.get(entity, {"state": "on", "attributes": {}})


def http_err(code=500):
    return urllib.error.HTTPError("http://x", code, "err", {}, None)


class Unit(unittest.TestCase):
    def r(self, ha=None, tvm=None):
        ha = ha or FakeHA()
        r = pr_tv.TVRemote(ha, None)
        if tvm:
            r.tv = tvm.TV(ha, sleep=lambda s: None)
        return r, ha

    def test_key_mapping_to_android_tv_remote_entities(self):
        r, ha = self.r()
        r.key("tcl", "DPAD_UP")
        r.key("onn", "VOLUME_DOWN")
        self.assertEqual(ha.calls, [
            ("remote", "send_command", {"entity_id": "remote.living_room_tv", "command": "DPAD_UP"}),
            ("remote", "send_command", {"entity_id": "remote.tv_box", "command": "VOLUME_DOWN"})])

    def test_never_the_old_cast_entities(self):
        for t in pr_tv.TVS.values():
            self.assertNotIn(t["player"], ("media_player.living_room_tv", "media_player.google_tv"))

    def test_whitelist(self):
        r, ha = self.r()
        for bad in ("POWER", "dpad_up", "KEYCODE_HOME", "SETTINGS", "TV_INPUT", "", None, ["HOME"], {"a": 1}, "text:hi"):
            with self.assertRaises(pr_tv.TVError) as e:
                r.key("tcl", bad)
            self.assertEqual(e.exception.status, 400)
        for bad_tv in ("TCL", "living", "", None, ["tcl"], "media_player.living_room_tv_2"):
            with self.assertRaises(pr_tv.TVError):
                r.key(bad_tv, "HOME")
        with self.assertRaises(pr_tv.TVError):
            r.app("tcl", "netflix")
        self.assertEqual(ha.calls, [])

    def test_all_whitelisted_keys_are_real_keycodes(self):
        known = {"DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_CENTER", "BACK", "HOME", "MENU", "VOLUME_UP",
                 "VOLUME_DOWN", "VOLUME_MUTE", "MEDIA_PLAY_PAUSE", "MEDIA_NEXT", "MEDIA_PREVIOUS", "MEDIA_REWIND",
                 "MEDIA_FAST_FORWARD", "DEL", "ENTER"}    # checked against androidtvremote2's RemoteKeyCode
        self.assertEqual(set(pr_tv.KEYS), known)

    def test_text_is_cleaned_and_capped(self):
        r, ha = self.r()
        r.text("onn", "star\x00 trek\n" + "x" * 100)
        cmd = ha.calls[-1][2]["command"]
        self.assertTrue(cmd.startswith("text:star trek"))
        self.assertEqual(len(cmd), len("text:") + pr_tv.MAX_TEXT)
        with self.assertRaises(pr_tv.TVError):
            r.text("onn", " \x01 ")

    def test_power(self):
        r, ha = self.r()
        self.assertIn("may not wake", r.power("tcl", True)["reply"])
        r.power("onn", False)
        self.assertEqual([c[1] for c in ha.calls], ["turn_on", "turn_off"])

    def test_errors_are_plain(self):
        r, _ = self.r(FakeHA(fail=http_err(500)))
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("tcl", "HOME")
        self.assertEqual((e.exception.status, e.exception.reply), (502, "The First TV is off or not answering."))
        r, _ = self.r(FakeHA(fail=urllib.error.URLError("refused")))
        with self.assertRaises(pr_tv.TVError) as e:
            r.state("onn")
        self.assertEqual((e.exception.status, e.exception.reply), (504, "Home Assistant did not answer."))
        r, _ = self.r(FakeHA(fail=socket.timeout()))
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("onn", "HOME")
        self.assertEqual(e.exception.status, 504)

    def test_no_token_says_so_and_never_calls(self):
        ha = pr_tv.HA("http://127.0.0.1:9", lambda: "")
        with self.assertRaises(pr_tv.TVError) as e:
            pr_tv.TVRemote(ha).key("tcl", "HOME")
        self.assertEqual(e.exception.status, 503)

    def test_inflight_cap(self):
        r, _ = self.r()
        for _ in range(4):
            r.inflight.acquire()
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("tcl", "HOME")
        self.assertEqual(e.exception.status, 429)

    def test_state(self):
        ha = FakeHA({"remote.living_room_tv": {"state": "on", "attributes": {"current_activity": "com.netflix.ninja"}},
                     "media_player.living_room_tv_2": {"state": "on", "attributes": {"app_id": "com.netflix.ninja",
                                                                               "volume_level": 0.12, "is_volume_muted": False}}})
        r, _ = self.r(ha)
        self.assertEqual(r.state("tcl"), {"tv": "tcl", "state": "on", "on": True, "app": "Netflix", "vol": 12, "muted": False})
        ha.states["remote.tv_box"] = {"state": "off", "attributes": {}}
        self.assertEqual(r.state("onn"), {"tv": "onn", "state": "off", "on": False, "app": ""})

    def test_tcl_youtube_tv_is_the_deep_link(self):
        r, ha = self.r(tvm=echo_tv)
        self.assertTrue(r.app("tcl", "youtubetv")["ok"])
        self.assertEqual(ha.calls, [("remote", "turn_on", {"entity_id": "remote.living_room_tv", "activity": echo_tv.YT_URL})])

    def test_onn_youtube_tv_is_the_key_sequence_and_locked(self):
        r, ha = self.r(tvm=echo_tv)
        self.assertTrue(r.app("onn", "youtubetv")["ok"])
        keys = [c[2].get("command") for c in ha.calls if c[1] == "send_command"]
        self.assertEqual(keys, [k for k, _ in echo_tv.onn_yt_keys()])
        self.assertEqual(ha.calls[0][1], "turn_on")
        r.yt_lock.acquire()
        try:
            with self.assertRaises(pr_tv.TVError) as e:
                r.app("onn", "youtubetv")
            self.assertEqual(e.exception.status, 409)
            r.key("onn", "HOME")            # plain keys never wait for that lock
        finally:
            r.yt_lock.release()

    def test_onn_youtube_tv_failure_is_reported(self):
        class Stuck(FakeHA):
            def state(self, entity):
                return {"state": "on", "attributes": {"current_activity": "launcher"}}
        r, _ = self.r(Stuck(), tvm=echo_tv)
        out = r.app("onn", "youtubetv")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reply"], echo_tv.YT_FAIL)


# ------------------------------------------------------------------ the real service against a fake HA
class _HAHandler(BaseHTTPRequestHandler):
    calls = []
    fail_entities = set()
    states = {}

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + FAKE_TOKEN:
            return self._send(401, {})
        ent = self.path.rsplit("/", 1)[-1]
        if ent in _HAHandler.states:
            return self._send(200, {"state": _HAHandler.states[ent], "attributes": {}})
        if ent == "remote.broken":
            return self._send(500, {})
        if ent.startswith("remote."):
            return self._send(200, {"state": "on", "attributes": {"current_activity": "com.netflix.ninja"}})
        return self._send(200, {"state": "on", "attributes": {"app_id": "com.netflix.ninja", "volume_level": 0.2}})

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer " + FAKE_TOKEN:
            return self._send(401, {})
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _HAHandler.calls.append((self.path, d))
        if d.get("entity_id") in _HAHandler.fail_entities:
            return self._send(500, {"message": "connection closed"})
        return self._send(200, [])


class WakeGuard(Unit):
    """Only Power/Home may wake a sleeping TV: any other key is refused without touching it."""
    ONN = "remote.tv_box"

    def off(self, st="off"):
        return FakeHA({self.ONN: {"state": st, "attributes": {}}, "remote.living_room_tv": {"state": st, "attributes": {}}})

    def test_refused_when_off_standby_unavailable_or_unknown(self):
        for st, reason in (("off", "asleep"), ("standby", "asleep"), ("unavailable", "unavailable"), ("unknown", "unknown")):
            r, ha = self.r(self.off(st))
            for k in sorted(pr_tv.KEYS - {"HOME"}):
                with self.assertRaises(pr_tv.TVError) as e:
                    r.key("onn", k)
                self.assertEqual((e.exception.status, e.exception.body["ok"], e.exception.body["reason"]), (409, False, reason), (st, k))
            with self.assertRaises(pr_tv.TVError):
                r.text("onn", "hi")
            self.assertEqual(ha.calls, [], st)

    def test_messages(self):
        r, _ = self.r(self.off())
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("tcl", "VOLUME_UP")
        self.assertEqual(e.exception.body["message"], "TV is off. Press Power or Home to wake it.")
        r, _ = self.r(self.off("unavailable"))
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("tcl", "VOLUME_UP")
        self.assertIn("not on the network", e.exception.reply)
        self.assertIn("Power may not wake", e.exception.reply)

    def test_home_power_and_youtube_may_wake(self):
        r, ha = self.r(self.off(), tvm=echo_tv)
        r.key("onn", "HOME")
        r.power("onn", True)
        r.power("tcl", True)
        r.app("tcl", "youtubetv")
        self.assertEqual([c[1] for c in ha.calls], ["send_command", "turn_on", "turn_on", "turn_on"])
        r.app("onn", "youtubetv")
        self.assertEqual(ha.calls[4][1], "turn_on")
        self.assertEqual(ha.calls[5][2]["command"], "HOME")

    def test_on_sends(self):
        r, ha = self.r(FakeHA({self.ONN: {"state": "on", "attributes": {}}}))
        r.key("onn", "VOLUME_UP")
        r.text("onn", "x")
        self.assertEqual(len(ha.calls), 2)

    def test_read_error_fails_closed_for_non_wake_keys(self):
        class Flaky(FakeHA):
            def state(self, entity):
                raise http_err(500)
        ha = Flaky()
        r, _ = self.r(ha)
        with self.assertRaises(pr_tv.TVError) as e:
            r.key("onn", "VOLUME_UP")
        self.assertEqual((e.exception.status, e.exception.body["reason"]), (409, "unknown"))
        r.key("onn", "HOME")          # wake key needs no read
        self.assertEqual([c[2]["command"] for c in ha.calls], ["HOME"])

    def test_fresh_read_every_press(self):
        ha = FakeHA({self.ONN: {"state": "on", "attributes": {}}})
        r, _ = self.r(ha)
        r.key("onn", "VOLUME_UP")
        ha.states[self.ONN] = {"state": "off", "attributes": {}}
        with self.assertRaises(pr_tv.TVError):
            r.key("onn", "VOLUME_UP")
        self.assertEqual(len(ha.calls), 1)

    def test_ui_has_guard(self):
        html = open(os.path.join(HERE, "index.html")).read()
        for needle in ("tvSetAsleep", "TV is off: Power or Home wakes it", "aria-disabled", "if (j.reason)"):
            self.assertIn(needle, html)


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ha = ThreadingHTTPServer(("127.0.0.1", 0), _HAHandler)
        threading.Thread(target=cls.ha.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp(prefix="pr-tv-")
        cls.port = selftest.free_port()
        env = dict(os.environ, PR_CONF_DIR=os.path.join(cls.tmp, "conf"), PR_STATE_DIR=os.path.join(cls.tmp, "state"),
                   PR_PORT=str(cls.port), PR_STUB="1", PR_COOKIE_SECURE="0",
                   PR_PUBLIC_ORIGIN="https://echo-host.example.ts.net:8443",
                   PR_TV_HA_URL=f"http://127.0.0.1:{cls.ha.server_address[1]}", HA_TOKEN=FAKE_TOKEN,
                   ECHO_ENV_FILE=os.path.join(cls.tmp, "no-env"))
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
        cls.ha.shutdown()
        audit = os.path.join(cls.tmp, "state", "audit.jsonl")
        rows = []
        if os.path.exists(audit):
            with open(audit) as f:
                rows = [json.loads(x) for x in f if x.strip()]
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)
        assert cls.token not in out and FAKE_TOKEN not in out, "token in service output"
        # (the shared gate's "csrf reject" security rows stay as they are; presses never write a row)
        bad = [r for r in rows if r.get("action") != "csrf reject" and "tv" in (r.get("action", "") + r.get("detail", "")).lower()]
        assert not bad, f"TV presses reached the audit log: {bad[:3]}"

    def setUp(self):
        _HAHandler.calls.clear()
        _HAHandler.fail_entities.clear()
        _HAHandler.states.clear()

    def paired(self, xff):
        c = selftest.Client(self.port, xff)
        self.assertEqual(c.req("POST", "/api/pair", {"token": self.token})[0], 200)
        return c

    def test_auth_and_csrf_required(self):
        anon = selftest.Client(self.port, "100.96.1.1")
        self.assertEqual(anon.req("POST", "/api/tv/key", {"tv": "tcl", "key": "HOME"})[0], 401)
        self.assertEqual(anon.req("GET", "/api/tv/state?tv=tcl")[0], 401)
        c = self.paired("100.96.1.2")
        self.assertEqual(c.req("POST", "/api/tv/key", {"tv": "tcl", "key": "HOME"}, csrf=False)[0], 403)
        self.assertEqual(c.req("POST", "/api/tv/key", {"tv": "tcl", "key": "HOME"}, origin="https://evil.example")[0], 403)
        self.assertEqual(_HAHandler.calls, [])

    def test_key_whitelist_and_mapping(self):
        c = self.paired("100.96.1.3")
        st, js, _, _ = c.req("POST", "/api/tv/key", {"tv": "onn", "key": "VOLUME_UP"})
        self.assertEqual((st, js), (200, {"ok": True}))
        self.assertEqual(_HAHandler.calls, [("/api/services/remote/send_command",
                                             {"entity_id": "remote.tv_box", "command": "VOLUME_UP"})])
        for body in ({"tv": "tcl", "key": "POWER"}, {"tv": "kitchen", "key": "HOME"}, {"tv": "tcl"},
                     {"tv": "tcl", "key": ["HOME"]}):
            self.assertEqual(c.req("POST", "/api/tv/key", body)[0], 400, body)
        self.assertEqual(c.req("POST", "/api/tv/service", {"domain": "lock", "service": "unlock"})[0], 404)
        self.assertEqual(c.req("POST", "/api/tv/power", {"tv": "tcl", "on": "yes"})[0], 400)
        self.assertEqual(c.req("POST", "/api/tv/app", {"tv": "tcl", "app": "netflix"})[0], 400)
        self.assertEqual(len(_HAHandler.calls), 1)

    def test_state_power_text(self):
        c = self.paired("100.96.1.4")
        st, js, _, _ = c.req("GET", "/api/tv/state?tv=tcl")
        self.assertEqual((st, js["on"], js["app"], js["vol"]), (200, True, "Netflix", 20))
        self.assertEqual(c.req("POST", "/api/tv/power", {"tv": "onn", "on": True})[0], 200)
        self.assertEqual(c.req("POST", "/api/tv/text", {"tv": "onn", "text": "cats"})[0], 200)
        self.assertEqual([x[0] for x in _HAHandler.calls], ["/api/services/remote/turn_on", "/api/services/remote/send_command"])
        self.assertEqual(_HAHandler.calls[1][1]["command"], "text:cats")

    def test_wake_guard_over_http(self):
        c = self.paired("100.96.1.8")
        _HAHandler.states["remote.tv_box"] = "off"
        st, js, _, _ = c.req("POST", "/api/tv/key", {"tv": "onn", "key": "VOLUME_UP"})
        self.assertEqual((st, js["ok"], js["reason"]), (409, False, "asleep"))
        self.assertEqual(_HAHandler.calls, [])          # a held key stops after the first refusal: nothing reached HA
        _HAHandler.states["remote.tv_box"] = "unavailable"
        self.assertEqual(c.req("POST", "/api/tv/key", {"tv": "onn", "key": "DPAD_UP"})[1]["reason"], "unavailable")
        self.assertEqual(c.req("POST", "/api/tv/text", {"tv": "onn", "text": "a"})[0], 409)
        self.assertEqual(_HAHandler.calls, [])
        self.assertEqual(c.req("POST", "/api/tv/key", {"tv": "onn", "key": "HOME"})[0], 200)
        self.assertEqual(c.req("POST", "/api/tv/power", {"tv": "onn", "on": True})[0], 200)
        self.assertEqual(len(_HAHandler.calls), 2)
        _HAHandler.states["remote.tv_box"] = "on"
        self.assertEqual(c.req("POST", "/api/tv/key", {"tv": "onn", "key": "VOLUME_UP"})[0], 200)

    def test_tv_off_error(self):
        c = self.paired("100.96.1.5")
        _HAHandler.fail_entities.add("remote.living_room_tv")
        st, js, _, _ = c.req("POST", "/api/tv/key", {"tv": "tcl", "key": "HOME"})
        self.assertEqual((st, js["reply"]), (502, "The First TV is off or not answering."))

    def test_rate_limit_allows_hold_but_stops_a_flood(self):
        c = self.paired("100.96.1.6")
        codes = []
        for _ in range(12):      # ~5 a second like a held button: never refused
            codes.append(c.req("POST", "/api/tv/key", {"tv": "tcl", "key": "VOLUME_DOWN"})[0])
            time.sleep(0.18)
        self.assertEqual(codes, [200] * 12)
        flood = [c.req("POST", "/api/tv/key", {"tv": "tcl", "key": "VOLUME_DOWN"})[0] for _ in range(60)]
        self.assertIn(429, flood)
        # the TV bucket is separate: the rest of the remote still answers
        self.assertEqual(c.req("GET", "/api/music/now")[0], 200)

    def test_power_app_text_slower_bucket(self):
        c = self.paired("100.96.1.7")
        codes = [c.req("POST", "/api/tv/power", {"tv": "onn", "on": False})[0] for _ in range(10)]
        self.assertIn(429, codes)


if __name__ == "__main__":
    unittest.main(verbosity=1)
