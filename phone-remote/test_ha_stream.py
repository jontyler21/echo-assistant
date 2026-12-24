#!/usr/bin/env python3
"""Tests for pr_ha (WebSocket client, HLS address, ffmpeg frame reader) and the Reolink smooth-video generator. No Home Assistant, no camera.
Run: python3 test_ha_stream.py"""
import base64
import hashlib
import io
import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import phone_remote as pr  # noqa: E402
import pr_ha  # noqa: E402

JPEG = lambda tag: b"\xff\xd8" + tag + b"\xff\xd9"      # noqa: E731


def ws_server(handler):
    """A one-connection WebSocket server on a free port; handler(conn_helpers) drives the conversation."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        c, _ = srv.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += c.recv(4096)
        key = [l.split(b": ")[1] for l in buf.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0].decode()
        acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        c.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())

        def send(obj):
            d = json.dumps(obj).encode()
            c.sendall(bytes([0x81]) + (bytes([len(d)]) if len(d) < 126 else bytes([126]) + struct.pack(">H", len(d))) + d)

        def recv():
            h = c.recv(2)
            n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", c.recv(2))[0]
            mask = c.recv(4)
            d = b""
            while len(d) < n:
                d += c.recv(n - len(d))
            return json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(d)))
        try:
            handler(send, recv)
        finally:
            c.close()
            srv.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


class Ws(unittest.TestCase):
    def test_hls_address_from_home_assistant(self):
        seen = []

        def handler(send, recv):
            send({"type": "auth_required"})
            seen.append(recv())
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True, "result": {"url": "/api/hls/abc123/master_playlist.m3u8"}})
        port = ws_server(handler)
        url = pr_ha.hls_url("camera.x", "SECRET", port=port)
        self.assertEqual(url, f"http://127.0.0.1:{port}/api/hls/abc123/master_playlist.m3u8")
        self.assertEqual(seen[0], {"type": "auth", "access_token": "SECRET"})
        self.assertEqual(seen[1], {"id": 1, "type": "camera/stream", "entity_id": "camera.x", "format": "hls"})

    def test_a_refused_token_and_a_failed_request_raise(self):
        def bad_auth(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_invalid"})
        with self.assertRaises(pr_ha.WSError):
            pr_ha.hls_url("camera.x", "nope", port=ws_server(bad_auth))

        def no_stream(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            recv()
            send({"id": 1, "type": "result", "success": False, "error": {"code": "not_supported"}})
        with self.assertRaises(pr_ha.WSError) as cm:
            pr_ha.hls_url("camera.x", "ok", port=ws_server(no_stream))
        self.assertIn("not_supported", str(cm.exception))

    def test_not_a_websocket_server_is_an_error(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        threading.Thread(target=lambda: srv.accept()[0].sendall(b"HTTP/1.1 200 OK\r\n\r\n"), daemon=True).start()
        with self.assertRaises(pr_ha.WSError):
            pr_ha.WS(port=srv.getsockname()[1], timeout=3)
        srv.close()


class Jpegs(unittest.TestCase):
    def test_frames_are_split_even_across_reads(self):
        stream = JPEG(b"one") + JPEG(b"two!") + b"\xff\xd8partial"
        chunks = [stream[i:i + 5] for i in range(0, len(stream), 5)]
        it = iter(chunks)
        self.assertEqual(list(pr_ha.split_jpegs(lambda n: next(it, b""))), [JPEG(b"one"), JPEG(b"two!")])

    def test_ffmpeg_reader_with_a_fake_encoder(self):
        code = "import sys,time\nfor i in range(4):\n sys.stdout.buffer.write(b'\\xff\\xd8'+bytes([65+i])+b'\\xff\\xd9'); sys.stdout.buffer.flush(); time.sleep(0.05)"
        ff = pr_ha.FfmpegFrames("x", cmd=[sys.executable, "-c", code])
        got = []
        while True:
            f = ff.get(2)
            if f is None:
                break
            got.append(f)
        self.assertEqual(got, [JPEG(bytes([65 + i])) for i in range(4)])
        self.assertTrue(ff.ended.wait(2))
        ff.close()

    def test_a_slow_reader_loses_old_frames_not_time(self):
        code = "import sys\nfor i in range(30):\n sys.stdout.buffer.write(b'\\xff\\xd8'+bytes([65+i%26])+b'\\xff\\xd9')\nsys.stdout.buffer.flush()"
        ff = pr_ha.FfmpegFrames("x", cmd=[sys.executable, "-c", code], depth=5)
        self.assertTrue(ff.ended.wait(3))
        self.assertEqual(ff.backlog(), 5)
        kept = [ff.get(1) for _ in range(5)]
        self.assertEqual(kept, [JPEG(bytes([65 + i % 26])) for i in range(25, 30)])      # the newest five of thirty
        ff.close()


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Reader:
    """A fake frame reader for the hub: frames are fed by the test."""

    def __init__(self):
        self.q, self.ended, self.closed = queue.Queue(), threading.Event(), False

    def get(self, timeout):
        try:
            return self.q.get(timeout=min(timeout, 0.05))
        except queue.Empty:
            return None

    def feed(self, *frames):
        for f in frames:
            self.q.put(f)

    def close(self):
        self.closed = True
        self.ended.set()


def until(cond, limit=3.0):
    end = time.time() + limit
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class Hub(unittest.TestCase):
    def make(self, **kw):
        self.readers, self.ended = [], []

        def open_reader():
            r = Reader()
            self.readers.append(r)
            return r
        kw.setdefault("idle_s", 5.0)
        kw.setdefault("retry_s", 0.05)
        self.hub = pr_ha.FrameHub(open_reader, on_end=lambda: self.ended.append(1), **kw)
        self.addCleanup(lambda: setattr(self.hub, "until", 0.0))
        return self.hub

    def test_a_viewer_joining_gets_the_held_frame_at_once_then_follows(self):
        hub = self.make()
        self.assertEqual(hub.wait_frame(-1, 0.05), (None, -1))            # nothing running yet
        hub.keep()
        self.assertTrue(until(lambda: self.readers))
        self.readers[0].feed(b"F1", b"F2", b"F3")
        self.assertTrue(until(lambda: hub.seq == 3))
        self.assertEqual(hub.wait_frame(-1, 0.05), (b"F3", 3))             # a late viewer: the newest, immediately
        self.assertEqual(hub.wait_frame(3, 0.05), (None, 3))               # nothing newer yet
        self.readers[0].feed(b"F4")
        self.assertEqual(hub.wait_frame(3, 2.0), (b"F4", 4))

    def test_a_reader_that_never_gets_a_frame_is_reopened(self):
        hub = self.make(stall_s=0.6)                                       # opened while the camera slept: it hangs, never ends
        hub.keep()
        self.assertTrue(until(lambda: len(self.readers) >= 2, 4.0))        # the silent reader was dropped and a new one opened
        self.readers[-1].feed(b"F1")
        self.assertTrue(until(lambda: hub.seq == 1))

    def test_it_stops_when_nobody_renews_it_and_starts_again_on_demand(self):
        hub = self.make(idle_s=0.3)
        hub.keep()
        self.assertTrue(until(lambda: self.readers))
        self.assertTrue(until(lambda: not hub.running, 3.0))
        self.assertTrue(self.readers[0].closed)                            # ffmpeg is told to stop
        self.assertIsNone(hub.latest)
        hub.keep()
        self.assertTrue(until(lambda: len(self.readers) == 2))

    def test_renewing_keeps_it_running(self):
        hub = self.make(idle_s=0.3)
        for _ in range(8):
            hub.keep()
            time.sleep(0.1)
        self.assertTrue(hub.running)
        self.assertEqual(len(self.readers), 1)

    def test_a_reader_that_dies_is_replaced_while_wanted(self):
        hub = self.make()
        hub.keep()
        self.assertTrue(until(lambda: self.readers))
        self.readers[0].feed(b"A")
        self.assertTrue(until(lambda: hub.seq == 1))
        self.readers[0].ended.set()                                        # ffmpeg exited
        self.assertTrue(until(lambda: len(self.readers) == 2))
        self.assertEqual(self.ended, [1])                                  # the caller was told (it forgets the stream address)
        self.readers[1].feed(b"B")
        self.assertEqual(hub.wait_frame(-1, 2.0)[0], b"B")

    def test_a_stream_that_cannot_be_opened_is_retried(self):
        tries = []

        def flaky():
            tries.append(1)
            if len(tries) < 3:
                raise OSError("down")
            r = Reader()
            r.feed(b"OK")
            return r
        hub = pr_ha.FrameHub(flaky, idle_s=5.0, retry_s=0.05)
        self.addCleanup(lambda: setattr(hub, "until", 0.0))
        hub.keep()
        self.assertEqual(hub.wait_frame(-1, 3.0)[0], b"OK")
        self.assertEqual(len(tries), 3)

    def test_an_old_frame_is_not_shown(self):
        hub = self.make()
        hub.STALE_S = 0.1
        hub.keep()
        self.assertTrue(until(lambda: self.readers))
        self.readers[0].feed(b"OLD")
        self.assertTrue(until(lambda: hub.seq == 1))
        time.sleep(0.3)
        self.assertEqual(hub.wait_frame(-1, 0.05), (None, -1))


class FakeHub:
    """pr_ha.FrameHub stand-in for the viewer: a script of frames (None = nothing within the wait)."""

    def __init__(self, script):
        self.script, self.keeps = list(script), 0

    def keep(self, seconds=None):
        self.keeps += 1

    def wait_frame(self, after, timeout):
        if self.script:
            f = self.script.pop(0)
            return (f, after + 1) if f is not None else (None, after)
        return None, after


class Viewer(unittest.TestCase):
    def setUp(self):
        old = pr.SMOOTH_VIDEO
        pr.SMOOTH_VIDEO = True
        self.addCleanup(lambda: setattr(pr, "SMOOTH_VIDEO", old))
        self.b = pr.ReolinkBackends()
        self.stills = 0

        def still():
            self.stills += 1
            return b"STILL"
        self.b.camera_frame = still

    def test_stills_while_the_reader_warms_up_then_its_frames(self):
        hub = FakeHub([None, None, b"S1", b"S2"])
        self.b._hub = hub
        g = self.b.camera_frames()
        self.assertEqual([next(g) for _ in range(4)], [b"STILL", b"STILL", b"S1", b"S2"])
        self.assertGreaterEqual(hub.keeps, 4)                                # every frame renews the reader
        g.close()

    def test_when_smooth_frames_stop_the_view_ends_so_the_viewer_reconnects(self):
        self.b._hub = FakeHub([b"S1", None])
        g = self.b.camera_frames()
        self.assertEqual(next(g), b"S1")
        with self.assertRaises(StopIteration):
            next(g)
        self.assertEqual(self.stills, 0)

    def test_the_old_two_fps_view_is_used_when_smooth_video_is_off(self):
        pr.SMOOTH_VIDEO = False
        self.b._ha = staticmethod(lambda path, data=None, timeout=15: FakeResp(
            b"--frameboundary\r\nContent-Type: image/jpeg\r\nContent-Length: 3\r\n\r\nabc\r\n"))
        self.assertEqual(list(self.b.camera_frames()), [b"abc"])

    def test_warm_starts_the_hub_only_when_smooth_video_is_on(self):
        hub = FakeHub([])
        self.b._hub = hub
        self.b.camera_warm()
        self.assertEqual(hub.keeps, 1)
        pr.SMOOTH_VIDEO = False
        self.b.camera_warm()
        self.assertEqual(hub.keeps, 1)
        self.assertTrue(self.b.camera_start())                               # the grant also keeps the reader running
        pr.SMOOTH_VIDEO = True
        self.b.camera_start()
        self.assertEqual(hub.keeps, 2)

    def test_the_hub_reads_go2rtc_first_then_hls(self):
        made = []
        old = pr_ha.FfmpegFrames
        pr_ha.FfmpegFrames = lambda url, fps=10, **k: made.append((url, k)) or "reader"
        self.addCleanup(lambda: setattr(pr_ha, "FfmpegFrames", old))
        self.b._rtsp_address = lambda: "rtsp://127.0.0.1:18554/cam"
        self.assertEqual(self.b._open_reader(), "reader")
        self.assertEqual(made[0][0], "rtsp://127.0.0.1:18554/cam")
        self.assertEqual(made[0][1]["depth"], pr.STREAM_RTSP_BACKLOG)
        self.assertIn("rtsp://127.0.0.1:18554/cam", made[0][1]["cmd"])

        def no_rtsp():
            raise OSError("no go2rtc")
        self.b._rtsp_address = no_rtsp
        self.b._rtsp = "stale"
        self.b._hls = ("http://x/hls", time.monotonic())
        self.assertEqual(self.b._open_reader(), "reader")
        self.assertEqual(made[1][0], "http://x/hls")
        self.assertIsNone(self.b._rtsp)                                      # the next lookup starts from scratch

    def test_the_hub_forgets_the_address_when_its_reader_ends(self):
        hub = self.b._get_hub()
        self.b._rtsp = "rtsp://x/cam"
        hub.on_end()
        self.assertIsNone(self.b._rtsp)

    def test_the_hls_address_is_reused_while_fresh(self):
        calls = []
        old = pr_ha.hls_url
        pr_ha.hls_url = lambda *a, **k: calls.append(1) or "http://x/new"
        self.addCleanup(lambda: setattr(pr_ha, "hls_url", old))
        self.b._hls = None
        self.assertEqual(self.b._stream_address(), "http://x/new")
        self.assertEqual(self.b._stream_address(), "http://x/new")
        self.assertEqual(len(calls), 1)


def rtsp_server(status_line):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = []

    def run():
        c, _ = srv.accept()
        got.append(c.recv(4096))
        c.sendall(status_line + b"\r\nCSeq: 1\r\n\r\n")
        c.close()
        srv.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1], got


class Go2rtc(unittest.TestCase):
    def test_rtsp_status(self):
        port, got = rtsp_server(b"RTSP/1.0 404 Not Found")
        self.assertEqual(pr_ha.rtsp_status(f"rtsp://127.0.0.1:{port}/cam"), 404)
        self.assertTrue(got[0].startswith(f"DESCRIBE rtsp://127.0.0.1:{port}/cam RTSP/1.0\r\n".encode()))
        port, _ = rtsp_server(b"RTSP/1.0 200 OK")
        self.assertEqual(pr_ha.rtsp_status(f"rtsp://127.0.0.1:{port}/cam"), 200)
        port, _ = rtsp_server(b"HTTP/1.1 200 OK")
        with self.assertRaises(OSError):
            pr_ha.rtsp_status(f"rtsp://127.0.0.1:{port}/cam")

    def test_name_is_platform_and_unique_id(self):
        seen = []

        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True, "result": {"platform": "reolink", "unique_id": "AB12_0_sub"}})
        self.assertEqual(pr_ha.go2rtc_name("camera.x", "T", port=ws_server(handler)), "reolink_AB12_0_sub")
        self.assertEqual(seen[0], {"id": 1, "type": "config/entity_registry/get", "entity_id": "camera.x"})

    def test_zone_create_sends_fields(self):
        seen = []
        zone = {"id": "school", "name": "School", "latitude": 50.5, "longitude": 10.5, "radius": 120, "icon": "mdi:map-marker"}

        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True, "result": zone})
        got = pr_ha.zone_create("T", "School", 50.5, 10.5, 120, port=ws_server(handler))
        self.assertEqual(got, zone)
        self.assertEqual(seen, [{"id": 1, "type": "zone/create", "name": "School", "latitude": 50.5, "longitude": 10.5,
                                 "radius": 120, "icon": "mdi:map-marker"}])

    def test_zone_list_and_delete_messages(self):
        seen = []

        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True, "result": [{"id": "school"}]})
        self.assertEqual(pr_ha.zone_list("T", port=ws_server(handler)), [{"id": "school"}])
        self.assertEqual(seen, [{"id": 1, "type": "zone/list"}])
        seen.clear()

        def handler2(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True, "result": None})
        self.assertIsNone(pr_ha.zone_delete("T", "school", port=ws_server(handler2)))
        self.assertEqual(seen, [{"id": 1, "type": "zone/delete", "zone_id": "school"}])

    def test_zone_delete_refused_raises(self):
        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            recv()
            send({"id": 1, "type": "result", "success": False, "error": {"code": "not_found", "message": "gone"}})
        with self.assertRaises(pr_ha.WSError):
            pr_ha.zone_delete("T", "nope", port=ws_server(handler))

    def test_register_sends_an_offer_and_closes_the_session(self):
        seen = []

        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            send({"id": 1, "type": "result", "success": True})
            send({"id": 1, "type": "event", "event": {"type": "session", "session_id": "s"}})
            send({"id": 1, "type": "event", "event": {"type": "answer", "answer": "v=0"}})
            seen.append(recv())
        self.assertTrue(pr_ha.go2rtc_register("camera.x", "T", port=ws_server(handler)))
        self.assertEqual((seen[0]["type"], seen[0]["entity_id"]), ("camera/webrtc/offer", "camera.x"))
        self.assertIn("a=recvonly", seen[0]["offer"])
        self.assertNotIn("a=candidate", seen[0]["offer"])
        time.sleep(0.2)
        self.assertEqual(seen[1], {"id": 2, "type": "unsubscribe_events", "subscription": 1})

    def _rtc_handler(self, seen, events, wait_unsub=True):
        def handler(send, recv):
            send({"type": "auth_required"})
            recv()
            send({"type": "auth_ok"})
            seen.append(recv())
            for e in events:
                send(e)
            if wait_unsub:
                seen.append(recv())
        return handler

    def _wait(self, cond, secs=2.0):
        t = time.monotonic() + secs
        while not cond() and time.monotonic() < t:
            time.sleep(0.02)
        return cond()

    def test_rtc_session_returns_answer_and_candidates_then_unsubscribes(self):
        seen = []
        ev = lambda e: {"id": 1, "type": "event", "event": e}      # noqa: E731
        port = ws_server(self._rtc_handler(seen, [
            {"id": 1, "type": "result", "success": True}, ev({"type": "session", "session_id": "s"}),
            ev({"type": "answer", "answer": "v=0\r\nANSWER"}),
            ev({"type": "candidate", "candidate": {"candidate": "candidate:1 1 tcp 1 100.1.2.3 18555 typ host", "sdpMLineIndex": 0, "sdpMid": "0"}}),
            ev({"type": "candidate", "candidate": "candidate:2 1 udp 1 100.1.2.3 4000 typ host"})]))
        s = pr_ha.RtcSession("camera.x", "T", "v=0\r\nOFFER", lambda: True, port=port, settle=0.15, poll=0.05)
        self.assertEqual((seen[0]["type"], seen[0]["entity_id"], seen[0]["offer"]), ("camera/webrtc/offer", "camera.x", "v=0\r\nOFFER"))
        self.assertEqual(s.answer, "v=0\r\nANSWER")
        self.assertEqual(s.candidates, [
            {"candidate": "candidate:1 1 tcp 1 100.1.2.3 18555 typ host", "sdpMid": "0", "sdpMLineIndex": 0},
            {"candidate": "candidate:2 1 udp 1 100.1.2.3 4000 typ host", "sdpMid": None, "sdpMLineIndex": 0}])
        self.assertFalse(s.closed.is_set())                     # held open: HA ends the session when the subscription goes
        time.sleep(0.2)
        self.assertEqual(len(seen), 1)
        s.close()
        self.assertTrue(self._wait(lambda: len(seen) == 2))
        self.assertEqual(seen[1], {"id": 2, "type": "unsubscribe_events", "subscription": 1})

    def test_rtc_session_ends_when_the_grant_does(self):
        seen, alive = [], [True]
        ev = lambda e: {"id": 1, "type": "event", "event": e}      # noqa: E731
        port = ws_server(self._rtc_handler(seen, [{"id": 1, "type": "result", "success": True}, ev({"type": "answer", "answer": "v=0"})]))
        s = pr_ha.RtcSession("camera.x", "T", "v=0", lambda: alive[0], port=port, settle=0.05, poll=0.05)
        alive[0] = False
        self.assertTrue(self._wait(lambda: len(seen) == 2))
        self.assertEqual(seen[1]["type"], "unsubscribe_events")
        self.assertTrue(s.closed.is_set())

    def test_rtc_session_go2rtc_error_raises_and_cleans_up(self):
        seen = []
        port = ws_server(self._rtc_handler(seen, [{"id": 1, "type": "result", "success": True},
                                                 {"id": 1, "type": "event", "event": {"type": "error", "code": "x", "message": "no stream"}}]))
        with self.assertRaises(pr_ha.WSError):
            pr_ha.RtcSession("camera.x", "T", "v=0", lambda: True, port=port, settle=0.05)
        self.assertTrue(self._wait(lambda: len(seen) == 2))
        self.assertEqual(seen[1]["type"], "unsubscribe_events")

    def test_rtc_session_refused_offer_raises(self):
        seen = []
        port = ws_server(self._rtc_handler(seen, [{"id": 1, "type": "result", "success": False, "error": {"message": "nope"}}]))
        with self.assertRaises(pr_ha.WSError):
            pr_ha.RtcSession("camera.x", "T", "v=0", lambda: True, port=port)

    def test_rtc_session_no_answer_times_out(self):
        seen = []
        port = ws_server(self._rtc_handler(seen, [{"id": 1, "type": "result", "success": True}]))
        t0 = time.monotonic()
        with self.assertRaises(pr_ha.WSError):
            pr_ha.RtcSession("camera.x", "T", "v=0", lambda: True, port=port, timeout=0.5)
        self.assertLess(time.monotonic() - t0, 3)

    def test_rtc_session_rejects_a_bad_offer_before_connecting(self):
        for bad in ("hello", None, "v=0" + "x" * pr_ha.RTC_MAX_OFFER):
            with self.assertRaises(ValueError):
                pr_ha.RtcSession("camera.x", "T", bad, lambda: True, port=1)

    def test_rtsp_command_is_low_delay(self):
        cmd = pr_ha.rtsp_cmd("rtsp://h/cam", 10)
        self.assertEqual(cmd[cmd.index("-i") + 1], "rtsp://h/cam")
        for flag in ("-fflags", "-analyzeduration", "-rtsp_transport"):
            self.assertIn(flag, cmd)

    def test_rtsp_command_scales_down_and_caps_rate(self):
        cmd = pr_ha.rtsp_cmd("rtsp://h/cam", 15, 5, 1920)
        vf = cmd[cmd.index("-vf") + 1]
        self.assertEqual(vf, "fps=15,scale=w='min(1920\\,iw)':h=-2:flags=bicubic")
        self.assertEqual(cmd[cmd.index("-q:v") + 1], "5")
        for flag in ("-fflags", "nobuffer", "-probesize"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("-vf") + 1:cmd.index("-vf") + 2], [vf])
        self.assertEqual(pr_ha.rtsp_cmd("rtsp://h/cam", 10)[pr_ha.rtsp_cmd("rtsp://h/cam", 10).index("-vf") + 1], "fps=10")

    def test_hls_reader_command_uses_the_same_filter(self):
        class P:
            stdout = None
        r = pr_ha.FfmpegFrames("http://h/x.m3u8", fps=15, quality=4, width=1280, popen=lambda *a, **k: P())
        self.assertIn("fps=15,scale=w='min(1280\\,iw)':h=-2:flags=bicubic", r.cmd)
        self.assertEqual(r.cmd[r.cmd.index("-q:v") + 1], "4")

    def test_camera_defaults_and_env_override(self):
        import importlib, os
        self.assertEqual((pr.HA_CAMERA, pr.CAMERA_WIDTH, pr.CAMERA_FPS, pr.CAMERA_QUALITY), ("camera.living_room_clear", 1920, 15, 5))
        keys = ("PR_CAMERA_ENTITY", "PR_CAMERA_WIDTH", "PR_CAMERA_FPS", "PR_CAMERA_QUALITY")
        saved = {k: os.environ.get(k) for k in keys}
        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            importlib.reload(pr)
        self.addCleanup(restore)
        os.environ.update(PR_CAMERA_ENTITY="camera.camera_1_fluent", PR_CAMERA_WIDTH="1280", PR_CAMERA_FPS="10", PR_CAMERA_QUALITY="x")
        importlib.reload(pr)
        self.assertEqual((pr.HA_CAMERA, pr.CAMERA_WIDTH, pr.CAMERA_FPS, pr.CAMERA_QUALITY),
                         ("camera.camera_1_fluent", 1280, 10, 5))     # bad number falls back to the default


if __name__ == "__main__":
    unittest.main()
