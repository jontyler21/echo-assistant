"""An adb daemon for tests: enough of the protocol for `adb connect, shell, exec-out, push, root, forward`. Commands run in this container.
The microphone program that setup pushes is an ARM program; starting it gives a live 16 kHz stream instead: quiet noise, and the speech files
that the test puts into /sim/say, one after the other."""
import array, json, os, random, re, socket, socketserver, struct, subprocess, threading, time, wave
from pathlib import Path

SIM = Path("/sim")
MIC = "/data/local/tmp/echo-mic/spicap"
RATE, FRAMES = 16000, 1280
MAX = 256 * 1024
CNXN, OPEN, OKAY, CLSE, WRTE = (int.from_bytes(x, "little") for x in (b"CNXN", b"OPEN", b"OKAY", b"CLSE", b"WRTE"))
BANNER = b"device::ro.product.name=lineage_checkers;ro.product.model=Echo Show 5;ro.product.device=checkers;features=shell_v2,cmd"


class Stream:
    """One adb stream. The client sends one block at a time and waits for our OKAY; so do we."""

    def __init__(self, link, ours, theirs):
        self.link, self.ours, self.theirs = link, ours, theirs
        self.inbox, self.ready, self.open = b"", threading.Semaphore(0), True
        self.more = threading.Condition()

    def write(self, data):
        for i in range(0, len(data), self.link.block):
            if not self.open:
                raise ConnectionError("closed by the client")
            self.link.send(WRTE, self.ours, self.theirs, data[i:i + self.link.block])
            if not self.ready.acquire(timeout=30):
                raise ConnectionError("the client stopped reading")
        if not self.open:
            raise ConnectionError("closed by the client")

    def read(self, n):
        with self.more:
            while len(self.inbox) < n:
                if not self.open:
                    raise ConnectionError("closed by the client")
                self.more.wait(1)
            out, self.inbox = self.inbox[:n], self.inbox[n:]
        return out

    def got(self, data):
        with self.more:
            self.inbox += data
            self.more.notify_all()
        self.link.send(OKAY, self.ours, self.theirs)

    def ended(self):
        self.open = False
        self.ready.release()
        with self.more:
            self.more.notify_all()


class Link(socketserver.BaseRequestHandler):
    def setup(self):
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.lock, self.streams, self.last, self.block = threading.Lock(), {}, 0, 4096

    def send(self, command, a, b, data=b""):
        with self.lock:
            self.request.sendall(struct.pack("<6I", command, a, b, len(data), sum(data) & 0xFFFFFFFF, command ^ 0xFFFFFFFF) + data)

    def exactly(self, n):
        out = b""
        while len(out) < n:
            part = self.request.recv(n - len(out))
            if not part:
                raise ConnectionError("gone")
            out += part
        return out

    def handle(self):
        try:
            while True:
                command, a, b, size, _sum, _magic = struct.unpack("<6I", self.exactly(24))
                data = self.exactly(size) if size else b""
                if command == CNXN:
                    self.block = min(b, MAX)
                    self.send(CNXN, 0x01000001, MAX, BANNER)
                elif command == OPEN:
                    self.last += 1
                    s = self.streams[self.last] = Stream(self, self.last, a)
                    self.send(OKAY, s.ours, s.theirs)
                    threading.Thread(target=self.serve, args=(s, data.rstrip(b"\0").decode()), daemon=True).start()
                elif b in self.streams:
                    s = self.streams[b]
                    if command == WRTE:
                        s.got(data)
                    elif command == OKAY:
                        s.ready.release()
                    elif command == CLSE:
                        s.ended()
                        del self.streams[b]
        except (ConnectionError, OSError):
            pass
        finally:
            for s in list(self.streams.values()):
                s.ended()

    def serve(self, s, service):
        try:
            if service.startswith("shell,v2"):
                shell(s, service.partition(":")[2], framed=True)
            elif service.startswith(("shell:", "exec:")):
                shell(s, service.partition(":")[2], framed=False)
            elif service == "sync:":
                sync(s)
            elif service == "root:":
                s.write(b"adbd is already running as root\n")
            elif service.startswith("localabstract:webview_devtools_remote_"):
                pages(s)
        except (ConnectionError, OSError):
            pass
        finally:
            if s.open:
                try:
                    self.send(CLSE, s.ours, s.theirs)
                except OSError:
                    pass


def shell(s, command, framed):
    def out(kind, data):
        s.write(bytes([kind]) + struct.pack("<I", len(data)) + data if framed else data)
    m = re.match(re.escape(MIC) + r"2? ", command)
    if m:
        microphone(s, stereo=len(command.split(" 2>")[0].split()) > 5)
        return
    p = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    while data := p.stdout.read1(4096):
        out(1, data)
    code = p.wait()
    if framed:
        out(3, bytes([code & 255]))


def speech():
    """The next waiting speech file as samples, or nothing."""
    for f in sorted((SIM / "say").glob("*.wav")):
        with wave.open(str(f)) as w:
            assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2), f
            data = array.array("h", w.readframes(w.getnframes()))
        f.rename(f.with_suffix(".said"))
        return data
    return array.array("h")


def microphone(s, stereo):
    program = Path(MIC).read_bytes()
    if program[:4] != b"\x7fELF" or program[18:20] != b"\x28\x00" or not os.access(MIC, os.X_OK):
        s.write(b"")
        return                      # not an ARM program: Android could not start it, and there would be no sound
    noise = random.Random(1)
    now, talking = time.monotonic(), array.array("h")
    while True:
        talking = talking or speech()
        chunk, talking = talking[:FRAMES], talking[FRAMES:]
        chunk.extend([0] * (FRAMES - len(chunk)))
        mic = array.array("h", (max(-32768, min(32767, x + noise.randint(-12, 12))) for x in chunk))
        if stereo:                  # the second channel is what the Echo's speaker plays: nothing
            both = array.array("h", [0]) * (2 * FRAMES)
            both[::2] = mic
            mic = both
        s.write(mic.tobytes())
        now += FRAMES / RATE
        time.sleep(max(0, now - time.monotonic()))


def sync(s):
    while True:
        what, n = s.read(4), struct.unpack("<I", s.read(4))[0]
        if what == b"QUIT":
            return
        name = s.read(n).decode()
        if what == b"STAT":
            try:
                st = os.stat(name)
                s.write(b"STAT" + struct.pack("<3I", st.st_mode, st.st_size, int(st.st_mtime)))
            except OSError:
                s.write(b"STAT" + bytes(12))
        elif what == b"SEND":
            path, _, mode = name.rpartition(",")
            data = b""
            while (kind := s.read(4)) == b"DATA":
                data += s.read(struct.unpack("<I", s.read(4))[0])
            s.read(4)               # DONE carries the file's time
            try:
                Path(path).write_bytes(data)
                os.chmod(path, int(mode) & 0o777)
                s.write(b"OKAY" + bytes(4))
            except OSError as e:
                why = str(e).encode()
                s.write(b"FAIL" + struct.pack("<I", len(why)) + why)
        else:
            why = b"not in this test"
            s.write(b"FAIL" + struct.pack("<I", len(why)) + why)


def pages(s):
    """WallPanel's debug socket: which page is on the screen."""
    s.read(1)
    try:
        url = (SIM / "page").read_text()
    except OSError:
        url = "about:blank"
    body = json.dumps([{"url": url, "title": "", "type": "page", "description": '{"visible": true}'}]).encode()
    s.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address, daemon_threads = True, True


print("adbd: ready", flush=True)
Server(("0.0.0.0", 5555), Link).serve_forever()
