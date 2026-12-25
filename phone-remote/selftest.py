#!/usr/bin/env python3
"""Starts phone-remote on 127.0.0.1 (random port, STUB back ends: nothing plays, no volume
changes, no device touched), with a throwaway token in a temp dir, and exercises every endpoint
with a fake phone client. Prints PASS/FAIL per check, plus RSS and idle CPU of the service.

  python3 -I selftest.py                 stub back ends only
  python3 -I selftest.py --real-speech   also: Kokoro says "pause the music", the host STT hears it,
                                         the phone router routes it (read-only; nothing is sent to the Echo)
"""
import http.client
import shutil
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ok_all = True


def check(name, cond, info=""):
    global ok_all
    ok_all &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name + (f"  ({info})" if info and not cond else ""))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Client:
    def __init__(self, port, xff="100.64.1.102"):
        self.port, self.xff, self.cookie = port, xff, None
        self.origin = f"http://127.0.0.1:{port}"

    def req(self, method, path, body=None, ctype="application/json", origin=True, csrf=True, host=None, extra=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        h = {"Host": host or f"127.0.0.1:{self.port}", "X-Forwarded-For": self.xff}
        if origin:
            h["Origin"] = self.origin if origin is True else origin
        if csrf:
            h["X-Phone-Remote"] = "1"
        if self.cookie:
            h["Cookie"] = "pr_s=" + self.cookie
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            h["Content-Type"] = ctype
        h.update(extra or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        sc = r.getheader("Set-Cookie") or ""
        if sc.startswith("pr_s="):
            v = sc.split(";")[0][5:]
            self.cookie = v or None
        c.close()
        try:
            js = json.loads(data)
        except ValueError:
            js = None
        return r.status, js, data, dict(r.getheaders())


class FakePeople(BaseHTTPRequestHandler):
    """Stub of the people service: GET /members and GET /trail?member=&day=."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakePeople.seen.append(self.path)
        body = json.dumps({"members": [{"key": "phone_a"}]} if self.path == "/members" else {"points": [], "q": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    port = free_port()
    tmp = tempfile.mkdtemp(prefix="pr-selftest-")
    ppl = ThreadingHTTPServer(("127.0.0.1", 0), FakePeople)
    threading.Thread(target=ppl.serve_forever, daemon=True).start()
    mapdir = os.path.join(tmp, "map")
    os.makedirs(os.path.join(mapdir, "glyphs", "Noto Sans Regular"))
    with open(os.path.join(mapdir, "area.pmtiles"), "wb") as fh:
        fh.write(bytes(range(256)) * 4)
    with open(os.path.join(mapdir, "glyphs", "Noto Sans Regular", "0-255.pbf"), "wb") as fh:
        fh.write(b"glyph")
    env = dict(os.environ, PR_CONF_DIR=os.path.join(tmp, "conf"), PR_STATE_DIR=os.path.join(tmp, "state"),
               PR_PORT=str(port), PR_STUB="1", PR_COOKIE_SECURE="0", PR_VOLUME_CAP="10",
               PR_PUBLIC_ORIGIN="https://echo-host.example.ts.net:8443", PR_CAMERA_GRANT_TTL="2",
               PR_PEOPLE="http://127.0.0.1:%d" % ppl.server_address[1], PR_MAP_DIR=mapdir)
    py = [sys.executable, "-I", os.path.join(HERE, "phone_remote.py")]
    subprocess.run(py + ["init"], env=env, check=True, capture_output=True)
    tpath = os.path.join(tmp, "conf", "token")
    check("token file mode 600, dir 700", stat.S_IMODE(os.stat(tpath).st_mode) == 0o600
          and stat.S_IMODE(os.stat(os.path.dirname(tpath)).st_mode) == 0o700)
    with open(tpath) as f:
        token = f.read().strip()
    srv = subprocess.Popen(py + ["serve"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        run_checks(port, token, tmp, srv.pid)
    finally:
        srv.terminate()
        out = srv.communicate(timeout=5)[0].decode()
        ppl.shutdown()
        ppl.server_close()
    check("service output never contains the token", token not in out)
    shutil.rmtree(tmp, ignore_errors=True)          # the throwaway token goes with it
    if "--real-speech" in sys.argv:
        real_speech()
    print("\nALL PASS" if ok_all else "\nSOME CHECKS FAILED")
    sys.exit(0 if ok_all else 1)


def run_checks(port, token, tmp, pid):
    c = Client(port)
    st, _, html, h = c.req("GET", "/", origin=False, csrf=False)
    check("GET / serves the page with a hash-only CSP", st == 200 and "sha256-" in h.get("Content-Security-Policy", "")
          and "unsafe-inline" not in h["Content-Security-Policy"])
    check("security headers (the page: no-cache, so its ETag revalidates)", h.get("X-Frame-Options") == "DENY"
          and h.get("Referrer-Policy") == "no-referrer" and h.get("Cache-Control") == "no-cache")
    check("page holds no token", token.encode() not in html)
    import hashlib
    etag = '"' + hashlib.sha256(html).hexdigest() + '"'
    check("CSP allows MapLibre's blob worker", "worker-src blob:; child-src blob:" in h.get("Content-Security-Policy", ""))
    check("GET / has the page's sha256 ETag", h.get("ETag") == etag, h.get("ETag"))
    st, _, body, h304 = c.req("GET", "/", origin=False, csrf=False, extra={"If-None-Match": etag})
    check("GET / with a matching If-None-Match -> 304, no body", st == 304 and body == b"" and h304.get("ETag") == etag, st)
    check("manifest", c.req("GET", "/manifest.webmanifest", origin=False)[0] == 200)
    check("icon", c.req("GET", "/icon.svg", origin=False)[0] == 200)
    check("healthz", c.req("GET", "/healthz", origin=False)[1] == {"ok": True})
    check("wrong Host header -> 421 (DNS rebinding)", c.req("GET", "/", host="192.0.2.20:%d" % port)[0] == 421)
    st, me, _, hme = c.req("GET", "/api/me")
    check("/api/me unauthenticated", me.get("authed") is False)
    check("API routes keep Cache-Control no-store", hme.get("Cache-Control") == "no-store"
          and c.req("GET", "/api/music/now")[3].get("Cache-Control") == "no-store")
    check("API without cookie -> 401", c.req("GET", "/api/music/now")[0] == 401)
    check("people and map without cookie -> 401", [c.req("GET", p)[0] for p in
          ("/api/people", "/api/people/trail?member=phone_a&day=2026-12-17", "/api/map/area.pmtiles")] == [401] * 3
          and FakePeople.seen == [])
    check("POST without Origin -> 403", c.req("POST", "/api/pair", {"token": token}, origin=False)[0] == 403)
    check("POST from other origin -> 403", c.req("POST", "/api/pair", {"token": token}, origin="https://evil.example")[0] == 403)
    check("POST without CSRF header -> 403", c.req("POST", "/api/pair", {"token": token}, csrf=False)[0] == 403)
    check("POST cross-site fetch -> 403", c.req("POST", "/api/pair", {"token": token},
                                                extra={"Sec-Fetch-Site": "cross-site"})[0] == 403)
    # lockout
    bad = Client(port, xff="100.64.0.99")
    codes = [bad.req("POST", "/api/pair", {"token": "x" * 43})[0] for _ in range(5)]
    check("5 wrong tokens -> 401s", codes == [401] * 5, codes)
    check("then locked out (even the right token)", bad.req("POST", "/api/pair", {"token": token})[0] == 429)
    check("other client not locked", c.req("POST", "/api/pair", {"token": token})[0] == 200 and c.cookie)
    check("/api/me authenticated", c.req("GET", "/api/me")[1].get("authed") is True)
    # a phone whose sign-in ran out keeps asking for a while: that is not guessing, and it must be able to pair again
    old = Client(port, xff="100.64.0.98")
    old.cookie = c.cookie[:-3] + "AAA"
    codes = [old.req("GET", "/api/music/now")[0] for _ in range(25)]
    check("stale cookie -> 401s", codes == [401] * 25, codes)
    check("and the phone can pair again", old.req("POST", "/api/pair", {"token": token})[0] == 200)
    # music
    for act in ("pause", "resume", "next", "previous"):
        st, js, _, _ = c.req("POST", "/api/music", {"action": act})
        check(f"music {act}", st == 200 and js.get("reply"))
    check("bad music action -> 400", c.req("POST", "/api/music", {"action": "rm -rf"})[0] == 400)
    levels = []
    for _ in range(4):
        st, js, _, _ = c.req("POST", "/api/music", {"action": "vol_up"})
        levels.append((st, js.get("reply") if js else None))
        time.sleep(0.6)
    nums = [int(r.split()[1].rstrip(".")) for s, r in levels if s == 200 and r and r.startswith("Volume")]
    check("vol_up: single steps, never above cap 10", nums and max(nums) <= 10 and nums[:2] == [9, 10], levels)
    check("vol_up at cap is refused", any("limit" in (r or "") for _, r in levels), levels)
    burst = [c.req("POST", "/api/music", {"action": "vol_down"})[0] for _ in range(8)]
    check("volume buttons are rate limited", 429 in burst, burst)
    st, js, _, _ = c.req("GET", "/api/music/now")
    check("now playing + queue", st == 200 and js.get("queue"))
    # play on phone (Spotify Connect hand-off; stub devices)
    st, js, _, _ = c.req("GET", "/api/music/devices")
    check("music devices", st == 200 and [d["id"] for d in js.get("devices", [])] == ["stub-echo", "stub-phone"], js)
    st, js, _, _ = c.req("POST", "/api/music/transfer", {"device": "stub-phone"})
    check("play on phone", st == 200 and js.get("device") == "Phone (stub)", js)
    st, js, _, _ = c.req("POST", "/api/music/transfer", {"to": "echo"})
    check("back to Echo", st == 200 and js.get("device") == "Echo Show 5", js)
    check("transfer to an unlisted device -> 409", c.req("POST", "/api/music/transfer", {"device": "x"})[0] == 409)
    check("transfer without a device -> 400", c.req("POST", "/api/music/transfer", {})[0] == 400)
    check("transfer POST from other origin -> 403",
          c.req("POST", "/api/music/transfer", {"to": "echo"}, origin="https://evil.example")[0] == 403)
    # voice
    pcm = b"\x00\x01" * 16000
    st, js, _, _ = c.req("POST", "/api/voice?speak=1", pcm, ctype="application/octet-stream")
    check("voice: PCM -> transcript -> route -> reply + audio", st == 200 and js.get("route") == "music:now"
          and js.get("audio"), js)
    check("voice: wrong content type -> 415", c.req("POST", "/api/voice", pcm, ctype="audio/webm")[0] == 415)
    check("voice: > 30 s refused", c.req("POST", "/api/voice", b"\0" * (16000 * 2 * 31),
                                         ctype="application/octet-stream")[0] == 400)
    st, js, _, _ = c.req("POST", "/api/text", {"text": "claude, how are you", "speak": False})
    check("text starting with a name the phone no longer routes -> plain fallback", st == 200 and js.get("route") == "other", js)
    st, js, _, _ = c.req("POST", "/api/text", {"text": "turn on the kitchen light"})
    check("no Home Assistant fallback", st == 200 and js.get("route") == "other", js)
    st, js, _, _ = c.req("POST", "/api/text", {"text": "where is the dog"})
    check("dog question", st == 200 and js.get("route") == "voice:dog.where", js)
    # dog panel: status text, watch switch, camera only behind a confirm grant
    st, js, _, _ = c.req("GET", "/api/dog/status")
    check("dog status: text fields only", st == 200 and js.get("ok") and js.get("region") == "bed"
          and "box" not in js and "regions" not in js, js)
    check("dog watch needs a boolean", c.req("POST", "/api/dog/watch", {"on": "yes"})[0] == 400)
    st, js, _, _ = c.req("POST", "/api/dog/watch", {"on": False})
    check("dog watch off", st == 200 and "paused" in js.get("reply", ""), js)
    check("dog watch POST without Origin -> 403", c.req("POST", "/api/dog/watch", {"on": True}, origin=False)[0] == 403)
    check("camera: no grant -> 403", c.req("GET", "/api/dog/snapshot")[0] == 403)
    check("camera: made-up grant -> 403", c.req("GET", "/api/dog/snapshot",
                                                extra={"X-Camera-Grant": "A" * 32})[0] == 403)
    check("camera grant POST from other origin -> 403",
          c.req("POST", "/api/dog/camera/grant", {}, origin="https://evil.example")[0] == 403)
    check("camera grant POST without CSRF header -> 403", c.req("POST", "/api/dog/camera/grant", {}, csrf=False)[0] == 403)
    check("camera save without grant -> 403", c.req("POST", "/api/dog/snapshot/save", {})[0] == 403)
    st, js, _, _ = c.req("POST", "/api/dog/camera/grant", {})
    grant = (js or {}).get("grant", "")
    check("camera grant issued (2 s in this test)", st == 200 and len(grant) >= 20 and js.get("ttl") == 2.0, js)
    g = {"X-Camera-Grant": grant}
    st, js, _, _ = c.req("GET", "/api/dog/camera/state?wait=5", extra=g)
    check("camera: grant starts the camera (stub), state live", st == 200 and js.get("state") == "live", js)
    check("camera: state without grant -> 403", c.req("GET", "/api/dog/camera/state")[0] == 403)
    st, _, img, h = c.req("GET", "/api/dog/snapshot", extra=g)
    check("camera: with grant -> one JPEG, no-store", st == 200 and h.get("Content-Type") == "image/jpeg"
          and img[:2] == b"\xff\xd8" and h.get("Cache-Control") == "no-store", st)
    check("camera: grant without the custom header -> 403", c.req("GET", "/api/dog/snapshot", csrf=False, extra=g)[0] == 403)
    check("camera: cross-site fetch with grant -> 403",
          c.req("GET", "/api/dog/snapshot", extra=dict(g, **{"Sec-Fetch-Site": "cross-site"}))[0] == 403)
    other = Client(port, xff="100.64.0.42")
    other.cookie = c.cookie
    check("camera: grant used from another client -> 403", other.req("GET", "/api/dog/snapshot", extra=g)[0] == 403)
    st, js, _, _ = c.req("POST", "/api/dog/snapshot/save", {}, extra=g)
    snapdir = os.path.join(tmp, "state", "snapshots")
    files = os.listdir(snapdir) if os.path.isdir(snapdir) else []
    check("camera save: private dir 700, file 600", st == 200 and len(files) == 1
          and stat.S_IMODE(os.stat(snapdir).st_mode) == 0o700
          and stat.S_IMODE(os.stat(os.path.join(snapdir, files[0])).st_mode) == 0o600, js)
    live = "/api/dog/camera/live?g=" + grant
    check("live view without same-origin fetch -> 403", c.req("GET", live)[0] == 403)
    check("live view with a made-up grant -> 403",
          c.req("GET", "/api/dog/camera/live?g=" + "B" * 32, extra={"Sec-Fetch-Site": "same-origin"})[0] == 403)
    st, _, body, h = c.req("GET", live, extra={"Sec-Fetch-Site": "same-origin"})   # runs until the grant ends
    check("live view: MJPEG for the life of the grant, then it ends", st == 200
          and h.get("Content-Type", "").startswith("multipart/x-mixed-replace") and body.count(b"\xff\xd8") >= 3,
          (st, body.count(b"\xff\xd8")))
    time.sleep(0.5)
    check("camera: expired grant -> 403", c.req("GET", "/api/dog/snapshot", extra=g)[0] == 403)
    st, js, _, _ = c.req("GET", "/api/dog/camera/power")
    check("camera turned off when the grant ran out (watchdog)", js.get("state") == "off" and js.get("granted") is False, js)
    check("camera: save after expiry -> 403 (frame dropped)", c.req("POST", "/api/dog/snapshot/save", {}, extra=g)[0] == 403)
    st, js, _, _ = c.req("POST", "/api/dog/camera/grant", {})
    g2 = {"X-Camera-Grant": js.get("grant", "")}
    st, js, _, _ = c.req("GET", "/api/dog/camera/state?wait=5", extra=g2)
    check("camera on again with a new grant", js.get("state") == "live", js)
    st, js, _, _ = c.req("POST", "/api/dog/camera/extend", {}, extra=g2)
    check("extend: one tap gives a fresh grant time", st == 200 and js.get("left", 0) > 1, js)
    check("extend without grant -> 403", c.req("POST", "/api/dog/camera/extend", {})[0] == 403)
    st, js, _, _ = c.req("POST", "/api/dog/camera/stop", {}, extra=g2)
    check("Stop turns the camera off at once", st == 200 and js.get("off") is True and js.get("state") == "off", js)
    check("camera: stopped grant -> 403", c.req("GET", "/api/dog/snapshot", extra=g2)[0] == 403)
    # people tab: proxy to the people service, local map files with Range
    # (own client address: the checks above have used up this client's "api" rate-limit bucket)
    c0, c = c, Client(port, xff="100.64.0.51")
    c.cookie = c0.cookie
    st, js, _, _ = c.req("GET", "/api/people")
    check("people: members passed through", st == 200 and js == {"members": [{"key": "phone_a"}]}, (st, js))
    check("people trail: bad member -> 400, service not called",
          c.req("GET", "/api/people/trail?member=../x&day=2026-12-17")[0] == 400 and FakePeople.seen == ["/members"])
    st, js, _, _ = c.req("GET", "/api/people/trail?member=phone_a&day=2026-12-17")
    check("people trail passed through", st == 200 and js.get("q") == "/trail?member=phone_a&day=2026-12-17", (st, js))
    st, _, body, h = c.req("GET", "/api/map/area.pmtiles", extra={"Range": "bytes=0-15"})
    check("map: Range read -> 206, 16 bytes, cached a day", st == 206 and body == bytes(range(16))
          and h.get("Content-Range") == "bytes 0-15/1024" and h.get("Cache-Control") == "private, max-age=86400", (st, h))
    st, _, body, h = c.req("GET", "/api/map/glyphs/Noto%20Sans%20Regular/0-255.pbf")
    check("map: glyphs served as protobuf", st == 200 and body == b"glyph" and h.get("Content-Type") == "application/x-protobuf", st)
    check("map: path outside the whitelist -> 404", [c.req("GET", "/api/map/" + p)[0] for p in
          ("../x", "glyphs/../../etc/passwd", "area.pmtiles.bak", "%2e%2e/conf/token")] == [404] * 4)
    c = c0
    # forged cookie, logout
    f = Client(port, xff="100.64.0.7")
    f.cookie = c.cookie[:-3] + "AAA"
    check("forged cookie -> 401", f.req("GET", "/api/music/now")[0] == 401)
    check("logout clears the cookie", c.req("POST", "/api/logout")[0] == 200 and c.cookie is None)
    check("after logout -> 401", c.req("GET", "/api/music/now")[0] == 401)
    # audit log
    ap = os.path.join(tmp, "state", "audit.jsonl")
    with open(ap) as fh:
        audit = fh.read()
    check("audit log mode 600, no token, no transcript", stat.S_IMODE(os.stat(ap).st_mode) == 0o600
          and token not in audit and "kitchen" not in audit and "how are you" not in audit and "qwerty" not in audit)
    check("audit log records actions", '"music pause"' in audit and '"pair"' in audit)
    check("audit log records camera grants, never frames", '"camera grant"' in audit and '"camera snapshot"' in audit
          and '"camera stop"' in audit and '"camera live view"' in audit and '"music transfer"' in audit
          and "stub-phone" not in audit
          and "JFIF" not in audit and "/9j/" not in audit)
    # resources
    with open(f"/proc/{pid}/status") as fh:
        rss = next(int(l.split()[1]) for l in fh if l.startswith("VmRSS")) // 1024
    check(f"RSS {rss} MB < 40 MB", rss < 40)

    def cpu():
        with open(f"/proc/{pid}/stat") as fh:
            p = fh.read().rsplit(")", 1)[1].split()
        return int(p[11]) + int(p[12])
    a = cpu()
    time.sleep(3)
    ticks = cpu() - a
    check(f"idle CPU over 3 s: {ticks} ticks", ticks <= 1)


def real_speech():
    """Kokoro -> 16 kHz -> host STT -> phone router (fake back ends). Read-only for the services."""
    import array
    import struct
    sys.path.insert(0, HERE)
    import phone_remote as pr
    import pr_core as core
    sys.path.insert(1, pr.LISTENER_DIR)
    import voice_commands as vc
    wav = pr.synthesize("Pause the music.")
    rate = struct.unpack("<I", wav[24:28])[0]
    a = array.array("h", wav[44:])
    out = array.array("h", (a[int(i * rate / 16000)] for i in range(int(len(a) * 16000 / rate))))
    text = pr.transcribe(out.tobytes())

    class F:
        def spotify_pending(self):
            return False

        def music(self, cmd):
            return "would " + cmd
    reply, label = core.Router(F(), vc).handle(text)
    check(f"real speech: heard {text!r} -> {label}", label == "music:pause", reply)


if __name__ == "__main__":
    main()
