#!/usr/bin/env python3
"""Tests for setup/probes.py: an open port is not enough, the program behind it has to answer. Docker holds a port open while its container restarts over and over."""
import socketserver, sys, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import probes as P


class Probes(unittest.TestCase):
    def serve(self, answer):
        """A server that reads once and sends answer(request); None hangs up without a word."""
        class H(socketserver.BaseRequestHandler):
            def handle(self):
                got = self.request.recv(1000)
                reply = answer(got)
                if reply:
                    self.request.sendall(reply)
        s = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s.server_address[1]

    def test_speech_services(self):
        good = self.serve(lambda got: b'{"type": "info", "data_length": 0}\n' if got == b'{"type": "describe"}\n' else None)
        self.assertTrue(P.wyoming("127.0.0.1", good))
        for bad in (lambda got: None, lambda got: b"nonsense\n", lambda got: b'{"type": "error"}\n', lambda got: b"[]\n"):
            self.assertFalse(P.wyoming("127.0.0.1", self.serve(bad)))

    def test_mqtt_with_and_without_a_password(self):
        seen = []

        def broker(got):
            seen.append(got)
            return b"\x20\x02\x00\x00" if b"\x00\x08echoshow\x00\x06secret" in got or got[9] == 2 else b"\x20\x02\x00\x05"
        port = self.serve(broker)
        self.assertTrue(P.mqtt("127.0.0.1", port))
        self.assertTrue(P.mqtt("127.0.0.1", port, "echoshow", "secret"))
        self.assertFalse(P.mqtt("127.0.0.1", port, "echoshow", "wrong"))
        self.assertEqual(seen[0][:12], b"\x10" + bytes([len(seen[0]) - 2]) + b"\x00\x04MQTT\x04\x02\x00\x0a")
        self.assertFalse(P.mqtt("127.0.0.1", self.serve(lambda got: None)))

    def test_a_closed_port(self):
        self.assertFalse(P.wyoming("127.0.0.1", 1))
        self.assertFalse(P.mqtt("127.0.0.1", 1))


if __name__ == "__main__":
    unittest.main()
