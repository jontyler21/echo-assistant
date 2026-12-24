"""Home Assistant helpers for the phone remote (stdlib only): a minimal WebSocket client, a live stream address (HLS) that Home Assistant
makes from the camera with its own saved login, and a reader that turns that stream into JPEG frames with ffmpeg. The camera's password
is never seen here. The WebSocket client speaks only what this needs: one JSON request, one JSON answer."""
import base64
import json
import os
import queue
import socket
import string
import struct
import subprocess
import threading
import time
import urllib.parse


class WSError(OSError):
    pass


def _mask(data, mask):
    return bytes(b ^ mask[i % 4] for i, b in enumerate(data))


class WS:
    def __init__(self, host="127.0.0.1", port=8123, path="/api/websocket", timeout=10):
        self.sock = socket.create_connection((host, port), timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("closed during the handshake")
            buf += chunk
            if len(buf) > 65536:
                raise WSError("handshake too long")
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise WSError("not upgraded")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def send(self, obj):
        data = json.dumps(obj).encode()
        n = len(data)
        head = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n))
        mask = os.urandom(4)
        self.sock.sendall(head + mask + _mask(data, mask))

    def _need(self, k):
        while len(self.buf) < k:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSError("closed")
            self.buf += chunk

    def recv(self):
        """The next JSON message (pings are answered, other control frames skipped)."""
        while True:
            self._need(2)
            op, n, off = self.buf[0] & 0x0F, self.buf[1] & 0x7F, 2
            if n == 126:
                self._need(4)
                n, off = struct.unpack(">H", self.buf[2:4])[0], 4
            elif n == 127:
                self._need(10)
                n, off = struct.unpack(">Q", self.buf[2:10])[0], 10
            if n > 4_000_000:
                raise WSError("message too big")
            self._need(off + n)
            payload, self.buf = self.buf[off:off + n], self.buf[off + n:]
            if op == 0x8:
                raise WSError("closed by the server")
            if op == 0x9:
                mask = os.urandom(4)
                self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + _mask(payload, mask))
                continue
            if op in (0x1, 0x2):
                return json.loads(payload)


def hls_url(entity, token, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    """The HLS address of a camera's live stream, made by Home Assistant (it uses the camera login it already has)."""
    ws = ws_cls(host, port, timeout=timeout)
    try:
        if ws.recv().get("type") != "auth_required":
            raise WSError("unexpected greeting")
        ws.send({"type": "auth", "access_token": token})
        if ws.recv().get("type") != "auth_ok":
            raise WSError("Home Assistant refused the token")
        ws.send({"id": 1, "type": "camera/stream", "entity_id": entity, "format": "hls"})
        msg = ws.recv()
        if not msg.get("success"):
            raise WSError("no stream: " + str((msg.get("error") or {}).get("code", "?")))
        return f"http://{host}:{port}" + urllib.parse.quote(msg["result"]["url"], safe="/:?=&%")
    finally:
        ws.close()


GO2RTC_RTSP = "rtsp://127.0.0.1:18554/"     # Home Assistant's own go2rtc re-streams cameras here (localhost only, no login)
_GO2RTC_SAFE = string.ascii_letters + string.digits + "._-"


def _authed(token, host, port, timeout, ws_cls):
    ws = ws_cls(host, port, timeout=timeout)
    try:
        if ws.recv().get("type") != "auth_required":
            raise WSError("unexpected greeting")
        ws.send({"type": "auth", "access_token": token})
        if ws.recv().get("type") != "auth_ok":
            raise WSError("Home Assistant refused the token")
    except BaseException:
        ws.close()
        raise
    return ws


def go2rtc_name(entity, token, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    """The name Home Assistant gives a camera in its go2rtc: <platform>_<unique_id> (as HA's go2rtc get_camera_identifier)."""
    ws = _authed(token, host, port, timeout, ws_cls)
    try:
        ws.send({"id": 1, "type": "config/entity_registry/get", "entity_id": entity})
        msg = ws.recv()
        if not msg.get("success"):
            raise WSError("no registry entry: " + str((msg.get("error") or {}).get("code", "?")))
        r = msg["result"]
        ident = entity if r.get("unique_id") is None else f"{r['platform']}_{r['unique_id']}"
        return urllib.parse.quote(ident, safe=_GO2RTC_SAFE)
    finally:
        ws.close()


def _zone_call(msg, token, host, port, timeout, ws_cls):
    """One zone request over the websocket; -> the result, or WSError when Home Assistant says success: false."""
    ws = _authed(token, host, port, timeout, ws_cls)
    try:
        ws.send(dict(msg, id=1))
        r = ws.recv()
        if not r.get("success"):
            raise WSError("zone request refused: " + str((r.get("error") or {}).get("code", "?")))
        return r.get("result")
    finally:
        ws.close()


def zone_list(token, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    """Home Assistant's storage zones (not zone.home): [{id, name, latitude, longitude, radius, icon, passive}]."""
    return _zone_call({"type": "zone/list"}, token, host, port, timeout, ws_cls)


def zone_create(token, name, lat, lon, radius, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    return _zone_call({"type": "zone/create", "name": name, "latitude": lat, "longitude": lon, "radius": radius,
                       "icon": "mdi:map-marker"}, token, host, port, timeout, ws_cls)


def zone_delete(token, zone_id, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    _zone_call({"type": "zone/delete", "zone_id": zone_id}, token, host, port, timeout, ws_cls)


def rtsp_status(url, timeout=5):
    """The status code of an RTSP DESCRIBE (200: the stream exists; 404: go2rtc does not know it yet). Reads only the reply's first line."""
    u = urllib.parse.urlsplit(url)
    with socket.create_connection((u.hostname, u.port or 554), timeout) as s:
        s.settimeout(timeout)
        s.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode())
        buf = b""
        while b"\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    parts = buf.split(b"\r\n", 1)[0].split()
    if len(parts) < 2 or not parts[0].startswith(b"RTSP/") or not parts[1].isdigit():
        raise OSError("not an RTSP reply")
    return int(parts[1])


def _dummy_offer():
    fp = ":".join("%02X" % b for b in os.urandom(32))
    return "\r\n".join(["v=0", "o=- 1 2 IN IP4 127.0.0.1", "s=-", "t=0 0", "a=group:BUNDLE 0", "m=video 9 UDP/TLS/RTP/SAVPF 102",
                        "c=IN IP4 0.0.0.0", "a=ice-ufrag:" + os.urandom(4).hex(), "a=ice-pwd:" + os.urandom(12).hex(),
                        "a=fingerprint:sha-256 " + fp, "a=setup:actpass", "a=mid:0", "a=recvonly", "a=rtcp-mux",
                        "a=rtpmap:102 H264/90000", "a=fmtp:102 packetization-mode=1;profile-level-id=42e01f", ""])


def go2rtc_register(entity, token, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS):
    """Home Assistant adds a camera to its go2rtc only when something asks for WebRTC. This asks once (an offer that never connects:
    no ICE candidates are sent) and closes the session at once, so the RTSP re-stream exists. True when HA answered."""
    ws = _authed(token, host, port, timeout, ws_cls)
    try:
        ws.send({"id": 1, "type": "camera/webrtc/offer", "entity_id": entity, "offer": _dummy_offer()})
        for _ in range(20):
            msg = ws.recv()
            if msg.get("type") == "result" and not msg.get("success"):
                return False
            ev = msg.get("event") or {}
            if ev.get("type") == "answer":
                return True
            if ev.get("type") == "error":
                return False
        return False
    finally:
        try:
            ws.send({"id": 2, "type": "unsubscribe_events", "subscription": 1})       # HA then closes the WebRTC session
        except OSError:
            pass
        ws.close()


RTC_MAX_OFFER = 20000         # characters of SDP; a phone's offer with all its candidates is a few KB


class RtcSession:
    """A WebRTC view of a camera through Home Assistant's go2rtc (smooth steering): the camera's own H.264 goes
    straight to the phone, with no JPEG step. The phone's offer goes in; the answer and this computer's ICE candidates come back at
    once (measured: all of them within 0.15 s, so `settle` waits 0.5 s after the answer and the phone needs no trickle). HA keeps the
    session only while this WebSocket subscription is open, so a thread holds it until close() or until alive() is false (the
    camera grant ended or the camera went off), checked every `poll` seconds."""

    def __init__(self, entity, token, offer, alive, host="127.0.0.1", port=8123, timeout=10, ws_cls=WS, settle=0.5, poll=1.0,
                 clock=time.monotonic):
        if not isinstance(offer, str) or not offer.startswith("v=0") or len(offer) > RTC_MAX_OFFER:
            raise ValueError("bad offer")
        self.alive, self.poll = alive, poll
        self.closed = threading.Event()
        self._ended = False
        self._lock = threading.Lock()
        self.ws = _authed(token, host, port, timeout, ws_cls)
        try:
            self.ws.send({"id": 1, "type": "camera/webrtc/offer", "entity_id": entity, "offer": offer})
            self.answer, self.candidates = self._collect(timeout, settle, clock)
        except BaseException:
            self._end()
            raise
        threading.Thread(target=self._hold, daemon=True, name="webrtc-hold").start()

    def _collect(self, timeout, settle, clock):
        answer, cands = None, []
        t_end = clock() + timeout
        self.ws.sock.settimeout(0.2)
        while clock() < t_end:
            try:
                msg = self.ws.recv()
            except (socket.timeout, TimeoutError):
                if answer is not None and clock() >= t_settle:
                    break
                continue
            if msg.get("type") == "result" and not msg.get("success"):
                raise WSError("Home Assistant refused the offer: " + str((msg.get("error") or {}).get("message", ""))[:120])
            ev = msg.get("event") or {}
            kind = ev.get("type")
            if kind == "error":
                raise WSError("go2rtc: " + str(ev.get("message", ""))[:120])
            if kind == "answer" and isinstance(ev.get("answer"), str):
                answer, t_settle = ev["answer"], clock() + settle
            elif kind == "candidate":
                c = ev.get("candidate")
                if isinstance(c, str):
                    c = {"candidate": c, "sdpMLineIndex": 0}
                if isinstance(c, dict) and isinstance(c.get("candidate"), str):
                    cands.append({"candidate": c["candidate"], "sdpMid": c.get("sdpMid"),
                                  "sdpMLineIndex": c.get("sdpMLineIndex") if isinstance(c.get("sdpMLineIndex"), int) else 0})
            if answer is not None and clock() >= t_settle:
                break
        if answer is None:
            raise WSError("no answer from Home Assistant")
        return answer, cands

    def _hold(self):
        try:
            self.ws.sock.settimeout(self.poll)
            while not self.closed.is_set() and self.alive():
                try:
                    msg = self.ws.recv()
                except (socket.timeout, TimeoutError):
                    continue
                if (msg.get("event") or {}).get("type") == "error":
                    break
        except Exception:
            pass                      # HA went away: the session is over either way
        finally:
            self._end()

    def close(self):
        """Ask the holding thread to end the session (it does within `poll` seconds)."""
        self.closed.set()

    def _end(self):
        with self._lock:
            if self._ended:
                return
            self._ended = True
        self.closed.set()
        try:
            self.ws.send({"id": 2, "type": "unsubscribe_events", "subscription": 1})       # HA then closes the WebRTC session
        except OSError:
            pass
        self.ws.close()


def video_filter(fps, width=None):
    """fps cap first (fewer frames to scale), then scale down to width (never up), aspect kept, even height."""
    return f"fps={fps}" + (f",scale=w='min({int(width)}\\,iw)':h=-2:flags=bicubic" if width else "")


def rtsp_cmd(url, fps=10, quality=5, width=None):
    """ffmpeg reading go2rtc's RTSP with the least buffering (measured: first frame about 2 s warm, frames steady at 10 fps)."""
    return ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32768",
            "-analyzeduration", "0", "-threads", "1", "-i", url, "-an", "-vf", video_filter(fps, width), "-f", "image2pipe", "-c:v", "mjpeg",
            "-q:v", str(quality), "-"]


def split_jpegs(read):
    """JPEG frames from a byte stream (read(n) -> bytes, b"" at the end): each runs from FFD8 to FFD9 (inside a JPEG every FF is escaped)."""
    buf = b""
    while True:
        chunk = read(65536)
        if not chunk:
            return
        buf += chunk
        while True:
            a = buf.find(b"\xff\xd8")
            if a < 0:
                buf = b""
                break
            b = buf.find(b"\xff\xd9", a + 2)
            if b < 0:
                buf = buf[a:]
                break
            yield buf[a:b + 2]
            buf = buf[b + 2:]
        if len(buf) > 8_000_000:
            return


class FfmpegFrames:
    """ffmpeg reading a stream address, a thread putting its JPEG frames in a queue (when it is full the oldest frame goes, so the delay
    cannot grow without limit). The stream arrives in bursts of whole segments, so the queue is deep and the reader paces itself.
    get(timeout) -> a frame, or None when ffmpeg has ended or nothing came in time (see .ended)."""

    def __init__(self, url, fps=10, quality=5, cmd=None, width=None, popen=subprocess.Popen, depth=90):
        self.cmd = cmd or ["ffmpeg", "-v", "error", "-live_start_index", "-1", "-i", url, "-an",
                           "-vf", video_filter(fps, width), "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", str(quality), "-"]
        self.q = queue.Queue(maxsize=depth)
        self.ended = threading.Event()
        self.proc = popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.thread = threading.Thread(target=self._pump, daemon=True, name="ffmpeg-frames")
        self.thread.start()

    def _pump(self):
        try:
            for frame in split_jpegs(self.proc.stdout.read1 if hasattr(self.proc.stdout, "read1") else self.proc.stdout.read):
                try:
                    self.q.put_nowait(frame)
                except queue.Full:
                    try:
                        self.q.get_nowait()
                    except queue.Empty:
                        pass
                    self.q.put_nowait(frame)
        except (OSError, ValueError):
            pass
        finally:
            self.ended.set()

    def get(self, timeout):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def backlog(self):
        return self.q.qsize()

    def close(self):
        try:
            self.proc.kill()
            self.proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        for f in (self.proc.stdout,):
            try:
                f.close()
            except (OSError, ValueError):
                pass


class FrameHub:
    """One long-lived frame reader shared by every viewer. The camera sends a full picture only every 4 s,
    and a new reader cannot show video until the next one, so a reader started per viewer takes 4 to 8 s. The hub keeps ONE reader
    running while the remote is open (callers renew it with keep(); it stops idle_s after the last renewal) and holds the latest frame in
    memory, so a viewer who joins gets a picture at once and follows the live frames. Frames never leave this object except to a caller
    that has already passed the grant checks; nothing is written to disk."""

    STALE_S = 6.0          # a held frame older than this is not shown

    def __init__(self, open_reader, idle_s=45.0, retry_s=2.0, clock=time.monotonic, log=lambda m: None, on_end=None, stall_s=10.0):
        self.open_reader, self.idle_s, self.retry_s, self.clock, self.log, self.on_end = open_reader, idle_s, retry_s, clock, log, on_end
        self.stall_s = stall_s     # a reader that gives no frame for this long is reopened (one opened while the camera slept never wakes up)
        self.cv = threading.Condition()
        self.until, self.running = 0.0, False
        self.latest, self.seq, self.t_latest = None, 0, 0.0

    def keep(self, seconds=None):
        """Keep (or start) the reader running for idle_s more seconds."""
        with self.cv:
            self.until = max(self.until, self.clock() + (self.idle_s if seconds is None else seconds))
            if not self.running:
                self.running = True
                threading.Thread(target=self._run, daemon=True, name="frame-hub").start()

    def _wanted(self):
        return self.clock() < self.until

    def _publish(self, frame):
        with self.cv:
            self.latest, self.seq, self.t_latest = frame, self.seq + 1, self.clock()
            self.cv.notify_all()

    def _run(self):
        try:
            while self._wanted():
                try:
                    reader = self.open_reader()
                except Exception as e:      # noqa: BLE001  the stream could not be opened: try again shortly
                    self.log(f"camera hub: could not open the stream ({type(e).__name__})")
                    time.sleep(self.retry_s)
                    continue
                try:
                    t_open = t_frame = self.clock()
                    first = True
                    self.log("camera hub: reader opened")
                    while self._wanted():
                        frame = reader.get(0.5)
                        if frame is not None:
                            self._publish(frame)
                            t_frame = self.clock()
                            if first:
                                first = False
                                self.log(f"camera hub: first frame {t_frame - t_open:.1f} s after the reader opened")
                        elif reader.ended.is_set():
                            self.log(f"camera hub: reader ended after {self.clock() - t_open:.1f} s")
                            break
                        elif self.clock() - t_frame > self.stall_s:
                            self.log(f"camera hub: no frames for {self.stall_s:g} s, reopening the stream")
                            break
                finally:
                    reader.close()
                with self.cv:
                    self.latest = None
                    self.cv.notify_all()
                if self._wanted():
                    if self.on_end:
                        self.on_end()
                    time.sleep(self.retry_s)
        finally:
            with self.cv:
                self.running, self.latest = False, None
                self.cv.notify_all()
                if self._wanted():          # a keep() arrived just as the thread was leaving: carry on
                    self.running = True
                    threading.Thread(target=self._run, daemon=True, name="frame-hub").start()

    def wait_frame(self, after_seq, timeout):
        """(frame, seq): the newest frame once its number is past after_seq (use -1 to take the held frame at once), or (None, after_seq)."""
        end = self.clock() + timeout
        with self.cv:
            while True:
                if self.latest is not None and self.seq != after_seq and self.clock() - self.t_latest < self.STALE_S:
                    return self.latest, self.seq
                left = end - self.clock()
                if left <= 0:
                    return None, after_seq
                self.cv.wait(left)
