"""Does the program behind a port really answer? An open port proves little: Docker keeps it open while the container behind it fails and starts again."""
import json
import socket
import struct

TIMEOUT_S = 5


def wyoming(host, port):
    """A speech service: ask what it is, and expect a description."""
    try:
        with socket.create_connection((host, port), TIMEOUT_S) as s, s.makefile("rb") as f:
            s.sendall(b'{"type": "describe"}\n')
            answer = json.loads(f.readline(1 << 20))
            return isinstance(answer, dict) and answer.get("type") == "info"
    except (OSError, ValueError):
        return False


def mqtt(host, port, user="", password=""):
    """An MQTT broker: does it let us in?"""
    def text(value):
        raw = value.encode()
        return struct.pack(">H", len(raw)) + raw
    login = text(user) + text(password) if user else b""
    body = text("MQTT") + bytes([4, 0xC2 if user else 0x02]) + struct.pack(">H", 10) + text("echo-doctor") + login
    if len(body) > 127:                 # one length byte is enough for our own names and passwords
        raise ValueError("the MQTT password is too long")
    try:
        with socket.create_connection((host, port), TIMEOUT_S) as s, s.makefile("rb") as f:
            s.sendall(b"\x10" + bytes([len(body)]) + body)
            ok = f.read(4) == b"\x20\x02\x00\x00"
            if ok:
                s.sendall(b"\xe0\x00")
            return ok
    except OSError:
        return False
