"""Offline tests for echo_actions.Warmer: Jarvis's instructions stay in the local model's cache. A small HTTP server on loopback stands in
for the model server, so the real requests, refused connections and restarts are tested. Run: python3 -I test_brain_warm.py"""
import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = tempfile.mkdtemp(prefix="warm-test-")
os.environ.update(ECHO_BRAIN="on", ECHO_DUCK="0", ECHO_MEM="0", ECHO_HEARD_LOG=TMP + "/heard.jsonl", ECHO_LOCAL_STATUS=TMP + "/st.json",
                  ECHO_LOCAL_LOG=TMP + "/l.jsonl", ECHO_NOTES_FILE=TMP + "/notes.json")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_actions as X  # noqa: E402
import echo_brain as B  # noqa: E402
import echo_local_tier as T  # noqa: E402


class Model:
    """A stand-in for llama-server that can be stopped and started again on the same port."""

    def __init__(self):
        self.port, self.srv, self.bodies, self.status, self.busy = 0, None, [], 200, False
        self.go = threading.Event()       # cleared: a request is held until it is set
        self.go.set()
        self.asked = threading.Event()    # a request has arrived

    def start(self):
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, d):
                b = json.dumps(d).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                self.send(200, [{"id": 0, "is_processing": me.busy or not me.go.is_set() and me.asked.is_set()}] if self.path == "/slots" else {"data": []})

            def do_POST(self):
                me.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                me.asked.set()
                me.go.wait(5)
                self.send(me.status, {"choices": []})
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def stop(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None


class Warm(unittest.TestCase):
    def setUp(self):
        self.m = Model()
        self.m.start()
        self.addCleanup(self.m.stop)
        self.addCleanup(self.m.go.set)
        self.now, self.leased, self.logs = 1000.0, False, []
        self.w = X.Warmer(T.LocalModel(port=self.m.port, model="m"), self.logs.append, clock=lambda: self.now, leased=lambda: self.leased)

    def test_sends_the_same_instructions_as_a_real_request(self):
        self.assertTrue(self.w.warm())
        b = self.m.bodies[0]
        self.assertEqual(b["messages"][0], B.messages("x")[0])
        self.assertEqual(b["tools"], json.loads(json.dumps(B.TOOLS)))
        self.assertEqual(b["max_tokens"], 1)

    def test_read_again_after_a_restart_and_only_once(self):
        self.w.check()
        self.w.check()
        self.assertEqual(len(self.m.bodies), 1)
        self.m.stop()
        self.w.check()
        self.m.start()
        self.w.check()
        self.w.check()
        self.assertEqual(len(self.m.bodies), 2)

    def test_read_again_when_a_reservation_ends(self):
        self.w.check()
        self.leased = True
        self.w.check()
        self.assertEqual(len(self.m.bodies), 1)      # hands off while somebody else has the model
        self.leased = False
        self.w.check()
        self.assertEqual(len(self.m.bodies), 2)

    def test_never_queued_behind_somebody_elses_work(self):
        self.m.busy = True
        self.w.check()
        self.assertEqual(self.m.bodies, [])
        self.m.busy = False
        self.w.check()
        self.assertEqual(len(self.m.bodies), 1)

    def test_a_failed_try_is_repeated_at_the_next_look(self):
        self.m.status = 500
        self.w.check()
        self.assertEqual(len(self.logs), 1)          # said once, not at every look
        self.w.check()
        self.assertEqual(len(self.logs), 1)
        self.m.status = 200
        self.w.check()
        self.w.check()
        self.assertEqual(len(self.m.bodies), 3)

    def test_wake_reads_again_after_a_quiet_time_only(self):
        self.w.warm()
        self.w.wake()
        self.assertEqual(len(self.m.bodies), 1)      # used just now: the conversation in the cache is kept
        self.now += X.WARM_FRESH_S + 1
        self.w.wake()
        self.assertEqual(len(self.m.bodies), 2)      # another program may have pushed the instructions out
        self.now += X.WARM_FRESH_S - 1
        self.w.used()
        self.now += 2
        self.w.wake()
        self.assertEqual(len(self.m.bodies), 2)      # a real request counts as well

    def test_one_at_a_time_and_a_real_request_can_tell(self):
        self.m.go.clear()
        t = threading.Thread(target=self.w.warm)
        t.start()
        self.assertTrue(self.m.asked.wait(5))
        self.assertTrue(self.w.running)
        self.assertFalse(self.w.warm())
        self.m.go.set()
        t.join(5)
        self.assertFalse(self.w.running)
        self.assertEqual(len(self.m.bodies), 1)

    def test_request_during_the_warm_up_gets_the_full_time(self):
        """The server is busy with OUR warm-up, not with somebody else: no short limit, which would send the request to the slow lanes."""
        self.m.go.clear()
        t = threading.Thread(target=self.w.warm)
        t.start()
        self.assertTrue(self.m.asked.wait(5))
        self.assertTrue(X.busy(self.w.lm))
        self.assertEqual(X.time_limit(self.w), B.TIMEOUT_S)
        self.m.go.set()
        t.join(5)
        self.m.busy = True
        self.assertEqual(X.time_limit(self.w), X.BUSY_TIMEOUT_S)

    def test_watching_goes_on_after_an_error(self):
        looks = []

        def look():
            looks.append(1)
            if len(looks) == 1:
                raise RuntimeError("x")
        self.w.check = look

        async def go():
            t = asyncio.ensure_future(self.w.run(asyncio.to_thread, every=0.01))
            end = time.monotonic() + 5
            while len(looks) < 3 and time.monotonic() < end:
                await asyncio.sleep(0.01)
            t.cancel()
        asyncio.run(go())
        self.assertGreaterEqual(len(looks), 3)

    def test_a_stuck_warm_up_does_not_hold_up_a_stop(self):
        """asyncio.run() waits for asyncio.to_thread's threads: systemd would kill the listener after 10 s."""
        import echo_listener as L
        self.m.go.clear()

        async def go():
            t = asyncio.ensure_future(self.w.run(L.in_daemon_thread))
            await asyncio.to_thread(self.m.asked.wait, 5)
            t.cancel()
        t0 = time.monotonic()
        asyncio.run(go())
        self.assertTrue(self.w.running)
        self.assertLess(time.monotonic() - t0, 2)
        with mock.patch.object(threading, "excepthook", lambda a: None):      # the abandoned thread finds its event loop gone, as at a real stop
            self.m.go.set()
            for t in threading.enumerate():
                if t.name == "tap-poll":
                    t.join(5)

    def test_model_down_is_no_error(self):
        self.m.stop()
        self.assertFalse(self.w.warm())
        self.w.check()
        self.w.wake()


if __name__ == "__main__":
    unittest.main()
