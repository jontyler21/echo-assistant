#!/usr/bin/env python3
"""Tests for setup/downloads.py against a real HTTPS server on this computer that drops connections, changes files and refuses, on purpose."""
import errno, hashlib, http.server, os, ssl, subprocess, sys, tempfile, threading, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import downloads as D

BODY = bytes(range(256)) * 4096         # 1 MiB
WANT = hashlib.sha256(BODY).hexdigest()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        s = self.server
        start = int(self.headers["Range"].split("=")[1].rstrip("-")) if self.headers.get("Range") else 0
        s.seen.append((self.path, start))
        step = s.script.pop(0) if s.script else "ok"
        self.close_connection = True
        if isinstance(step, int):
            self.send_response(step)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if step.startswith("to "):
            self.send_response(302)
            self.send_header("Location", step[3:])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = {"other": b"x" * len(BODY), "longer": BODY + b"more", "shorter": BODY[:1000]}.get(step, BODY)
        if start and step != "no range":
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        else:
            start = 0
            self.send_response(200)
        self.send_header("Content-Length", str(len(body) - start))
        self.end_headers()
        self.wfile.write(body[start:start + 300_000] if step == "cut" else body[start:])


class Downloads(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t = tempfile.TemporaryDirectory()
        cls.addClassCleanup(t.cleanup)
        cert, key = Path(t.name, "c.pem"), Path(t.name, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert], check=True, capture_output=True)
        p = mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(cert), "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        p.start()
        cls.addClassCleanup(p.stop)
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        cls.srv.socket = tls.wrap_socket(cls.srv.socket, server_side=True)
        cls.srv.handle_error = lambda *a: None
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.srv.server_close)
        cls.addClassCleanup(cls.srv.shutdown)
        cls.url = f"https://127.0.0.1:{cls.srv.server_port}/"

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dest = Path(t.name) / "m.bin"
        self.srv.script, self.srv.seen, self.waits, self.said = [], [], [], []

    def get(self, *script, urls=None, size=len(BODY)):
        self.srv.script = list(script)
        D.fetch(urls or self.url + "a", self.dest, WANT, size, sleep=self.waits.append, say=self.said.append)

    def failed(self, *script, **kw):
        with self.assertRaises(D.DownloadError) as c:
            self.get(*script, **kw)
        self.assertFalse(self.dest.exists())
        return str(c.exception)

    def parts(self):
        return [p.name for p in self.dest.parent.iterdir() if p != self.dest]

    def test_a_good_file_gets_its_name_and_leaves_nothing_else(self):
        self.get()
        self.assertEqual(self.dest.read_bytes(), BODY)
        self.assertEqual(self.parts(), [])

    def test_a_cut_connection_goes_on_where_it_stopped(self):
        self.get("cut", "cut", "ok")
        self.assertEqual(self.dest.read_bytes(), BODY)
        self.assertEqual([s for _p, s in self.srv.seen], [0, 300_000, 600_000])

    def test_the_next_run_goes_on_where_the_last_one_stopped(self):
        self.failed("cut", *[503] * 20)
        self.srv.seen.clear()
        self.get()
        self.assertEqual(self.srv.seen, [("/a", 300_000)])
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_a_server_that_cannot_resume_starts_again(self):
        self.get("cut", "no range")
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_a_busy_server_is_asked_again_with_growing_waits(self):
        self.get(503, 429, 500, "ok")
        self.assertEqual(len(self.waits), 3)
        self.assertEqual(self.waits, sorted(self.waits))
        self.assertGreater(self.waits[2], self.waits[0])

    def test_progress_starts_the_count_of_failures_again(self):
        self.get("cut", 503, 503, "cut", 503, 503, "cut", 503, "ok")
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_a_missing_file_is_not_asked_for_twice(self):
        self.assertIn("404", self.failed(404))
        self.assertEqual(len(self.srv.seen), 1)
        self.assertEqual(self.waits, [])

    def test_the_second_address_is_used_when_the_first_has_no_file(self):
        self.get(404, "ok", urls=(self.url + "a", self.url + "b"))
        self.assertEqual([p for p, _s in self.srv.seen], ["/a", "/b"])

    def test_the_second_address_is_used_when_the_first_has_another_file(self):
        self.get("other", "ok", urls=(self.url + "a", self.url + "b"))
        self.assertEqual(self.srv.seen, [("/a", 0), ("/b", 0)])

    def test_a_replaced_file_is_never_kept_and_the_message_says_so(self):
        for step in ("other", "longer", "shorter"):
            with self.subTest(step):
                msg = self.failed(step)
                self.assertIn("has been changed", msg)
                self.assertIn(WANT, msg)
                self.assertEqual(self.parts(), [])

    def test_a_damaged_beginning_is_thrown_away_and_fetched_again(self):
        self.failed("cut", *[503] * 20)
        part = self.dest.parent / self.parts()[0]
        part.write_bytes(b"?" * 300_000)
        self.get()
        self.assertEqual(self.dest.read_bytes(), BODY)

    def test_an_address_that_leads_away_from_https_is_refused(self):
        plain = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        plain.script, plain.seen = [], []
        threading.Thread(target=plain.serve_forever, daemon=True).start()
        self.addCleanup(plain.server_close)
        self.addCleanup(plain.shutdown)
        self.assertIn("without https", self.failed(f"to http://127.0.0.1:{plain.server_port}/x"))
        self.assertEqual(self.parts(), [])

    def test_too_little_disk_space_is_said_before_anything_is_fetched(self):
        msg = self.failed(size=1 << 60)
        self.assertIn("disk space", msg)
        self.assertEqual(self.srv.seen, [])

    def test_a_disk_that_fills_up_is_not_retried(self):
        with mock.patch.object(D, "_append", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.assertIn("No space left", self.failed())
        self.assertEqual(len(self.srv.seen), 1)

    def test_no_network_says_so_and_how_to_go_on(self):
        msg = self.failed(urls="https://127.0.0.1:1/x")
        self.assertIn("run the same command again", msg)


if __name__ == "__main__":
    unittest.main()
