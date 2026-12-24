"""Wake glow. There was no visible border glow on "Hey Jarvis". The listener did post wake -> listening and the
overlay did draw it, but the edge glow was a 3 px teal line with a faint 34 px glow that blended into the blue
dashboard. These tests keep the whole chain in place: the listener posts the states in order, the wake path sets them,
the overlay's edge glow stays bold enough to see, and all pages agree on one cache-bust version."""
import http.server, inspect, json, os, re, shutil, subprocess, sys, threading, time, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_listener as L

TMP = os.path.dirname(HERE)                       # /opt/echo-assistant
OVERLAY = os.path.join(TMP, "web", "voice-overlay.js")
PAGES = [os.path.join(TMP, "web", p) for p in ("dashboard.html", "claude-dashboard.html", "cooking.html", "agenda.html")]


class Posts(unittest.TestCase):
    def test_voice_state_posts_wake_then_listening_in_order(self):
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                got.append(json.loads(self.rfile.read(n)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            vs = L.VoiceState(url=f"http://127.0.0.1:{srv.server_port}/api/voice_state")
            vs.set("wake")
            vs.set("listening")
            t0 = time.time()
            while len(got) < 2 and time.time() - t0 < 3:
                time.sleep(0.02)
        finally:
            srv.shutdown()
        self.assertEqual([m["state"] for m in got[:2]], ["wake", "listening"])
        self.assertEqual(vs.state, "listening")


class WakePath(unittest.TestCase):
    def test_wake_word_path_sets_wake_and_listening_like_the_tap(self):
        ws = inspect.getsource(L.Listener.wake_session)
        # the wake detection itself flashes the screen at once, before the log line
        self.assertRegex(ws, r'det\.result\(\)[\s\S]{0,200}self\.vs\.set\("wake"\)')
        self.assertIn('self.vs.set("wake")', inspect.getsource(L.Listener._tap_start))
        # after any detection (wake word or tap) the main loop moves to listening before the capture
        src = inspect.getsource(L.Listener)
        self.assertRegex(src, r'self\.detections \+= 1[\s\S]{0,400}self\.vs\.set\("listening"\)')


def css_num(pat, s):
    m = re.search(pat, s)
    if not m:
        raise AssertionError(f"pattern not found in the overlay: {pat}")
    return float(m.group(1))


class OverlayLooks(unittest.TestCase):
    def setUp(self):
        self.src = open(OVERLAY).read()

    def test_edge_is_default(self):
        self.assertIn("|| 'edge') === 'full'", self.src)

    def test_glow_is_bold_enough_to_see(self):
        s = self.src
        self.assertGreaterEqual(css_num(r"\.vo-e-glow\{[^']*border:(\d+)px solid", s), 5)
        self.assertGreaterEqual(css_num(r"inset 0 0 (\d+)px \d+px rgba\(var\(--e\)", s), 48)
        self.assertGreaterEqual(css_num(r"inset 0 0 \d+px \d+px rgba\(var\(--e\),([.\d]+)\)", s), 0.7)
        breathe = re.search(r"@keyframes vo-e-breathe\{([^']*)\}'", s).group(1)
        self.assertGreaterEqual(min(float(x) for x in re.findall(r"opacity:([.\d]+)", breathe)), 0.6)
        wake_in = re.search(r"@keyframes vo-e-in\{([^']*)\}'", s).group(1)
        self.assertGreaterEqual(float(re.findall(r"opacity:([.\d]+)", wake_in)[-1]), 0.9)
        self.assertGreaterEqual(css_num(r"vo-night \.vo-e-dim\{opacity:([.\d]+)\}", s), 0.65)

    def test_listening_colour_is_bright(self):
        r, g, b = (int(x) for x in re.search(r"--e:(\d+),(\d+),(\d+)\}'", self.src).groups())
        self.assertGreaterEqual(min(g, b), 210)   # bright cyan, not the old dim teal (64,196,204)

    def test_render_makes_the_edge_visible(self):
        body = re.search(r"function render\(state, d\) \{([\s\S]*?)\n  \}", self.src).group(1)
        self.assertIn("root.style.visibility = 'visible'", body)
        self.assertIn("'vo-on vo-' + state", body)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_overlay_parses(self):
        subprocess.run(["node", "--check", OVERLAY], check=True, capture_output=True)


class Pages(unittest.TestCase):
    def test_pages_agree_on_one_cache_version(self):
        found = {p: re.findall(r'src="voice-overlay\.js\?v=(\d+)"', open(p).read()) for p in PAGES}
        self.assertTrue(all(len(v) == 1 for v in found.values()), found)
        self.assertEqual(len({v[0] for v in found.values()}), 1, found)


if __name__ == "__main__":
    unittest.main()
