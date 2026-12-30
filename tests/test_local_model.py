#!/usr/bin/env python3
"""Tests for setup/local_model.py and the installer's "model" command. No network, no real model: a small program stands in for the
model server and answers over loopback, well or badly, as each test wants."""
import hashlib, http.server, importlib.util, io, json, os, stat, sys, tarfile, tempfile, threading, time, tomllib, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import local_model as M  # noqa: E402

BIG = M.Machine(32000, 8, True)
SMALL = M.Machine(7900, 4, True)
CARD = M.Gpu("Vulkan0", "NVIDIA GeForce RTX 3060", 12288, 11800)
SETTINGS = """# mine
[host]
lan_ip = "10.0.0.5"
timezone = "Europe/Berlin"
data_dir = "{d}/data"
[echo]
ip = "10.0.0.9"
[home_assistant]
config_dir = "{d}/ha"
[local_model]                    # decides
enabled = false                  # keep this comment
port = {port}
[tv]
enabled = false
"""

FAKE = '''#!{python}
import http.server, json, os, re, sys
if "--list-devices" in sys.argv:
    print("Available devices:")
    print(os.environ.get("FAKE_DEVICES", "  (none)"))
    raise SystemExit(0)
if os.environ.get("FAKE_MODE") == "crash":
    print("cannot load this model"); raise SystemExit(1)
port = int(sys.argv[sys.argv.index("--port") + 1])
cases = {{c["text"]: c for c in json.load(open({cases!r}))["cases"]}}
def plain(v):                       # a pattern such as ~\\b(4|four)\\b -> a text that it matches
    return re.sub(r"\\((\\w+)\\|\\w+\\)", r"\\1", v[1:]).replace("\\\\b", "").strip("^$").split("|")[0] if v[:1] == "~" else v
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, d):
        b = json.dumps(d).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self.reply({{"status": "ok"}})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = body["messages"][-1]["content"].split("\\n")[1:2]
        c = cases.get(text[0]) if text else None
        calls = [["ignore", {{}}]] if c is None or os.environ.get("FAKE_MODE") == "silent" else c["expect"][0]
        fill = lambda k, v: [fill(k, x) for x in v] if isinstance(v, list) else plain(v) if isinstance(v, str) else v
        need = {{"answer": {{"text": "Hm."}}, "weather": {{"question": "x"}}, "web_search": {{"query": "x", "question": "x"}}, "ask_claude": {{"question": "x"}}}}
        self.reply({{"choices": [{{"message": {{"content": None, "tool_calls": [{{"function": {{"name": n, "arguments": json.dumps(need.get(n, {{}}) | {{k: fill(k, v) for k, v in a.items()}})}}}} for n, a in calls]}}}}]}})
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


class Choosing(unittest.TestCase):
    def ids(self, mach, cards, only=None):
        return [(p.model.id, p.device) for p in M.picks(mach, cards, only)[0]]

    def test_a_card_with_room_gets_the_best_model(self):
        self.assertEqual(self.ids(BIG, [CARD])[0], (M.MODELS[0].id, "Vulkan0"))

    def test_what_is_free_counts_not_what_the_card_has(self):
        self.assertTrue(all(d == "none" for _m, d in self.ids(BIG, [CARD._replace(free_mb=900)])))

    def test_a_weak_computer_gets_nothing_and_a_reason_for_each_model(self):
        good, no = M.picks(M.Machine(3900, 2, True), [])
        self.assertEqual((good, len(no)), ([], len(M.MODELS)))

    def test_no_avx2_means_no_model_on_the_processor(self):
        self.assertEqual(self.ids(BIG._replace(avx2=False), []), [])

    def test_memory_for_the_rest_of_the_assistant_is_kept_free(self):
        for m in M.MODELS:
            self.assertEqual(self.ids(M.Machine(m.ram_mb + M.OTHERS_MB - 1, 64, True), [], m.id), [])

    def test_reading_the_card_list(self):
        text = ("Available devices:\n  Vulkan0: Intel(R) UHD Graphics 770 (ADL-S GT1) (23830 MiB, 21000 MiB free)\n  Vulkan1: NVIDIA GeForce RTX 3060 (12288 MiB, 11800 MiB free)\n"
                "  Vulkan2: AMD Radeon RX 7800 XT (RADV NAVI32) (16368 MiB, 15000 MiB free)\n  Vulkan3: AMD Radeon Graphics (RADV RENOIR) (15900 MiB, 15000 MiB free)\n"
                "  Vulkan4: Intel(R) Arc(tm) B580 Graphics (BMG G21) (12216 MiB, 11000 MiB free)\n  Vulkan5: llvmpipe (LLVM 19.1.7, 256 bits) (31000 MiB, 31000 MiB free)\n")
        self.assertEqual([g.id for g in M.parse_devices(text, [16368, 512])], ["Vulkan2", "Vulkan1", "Vulkan4"])
        self.assertEqual(M.parse_devices("Available devices:\n  (none)\n"), [])

    def test_reading_this_computer(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "meminfo").write_text("MemTotal:       16305872 kB\n"); (t / "cpuinfo").write_text("flags\t\t: fpu avx avx2 fma\n")
            for i in range(8):
                p = t / f"cpu{i}/topology"; p.mkdir(parents=True); (p / "thread_siblings_list").write_text(f"{i % 4},{i % 4 + 4}\n")
            m = M.machine(t, t)
        self.assertEqual((m.ram_mb, m.cores, m.avx2), (15923, 4, True))

    def test_the_server_stays_on_this_computer(self):
        for dev in ("none", "Vulkan0"):
            a = M.server_args(Path("/m"), M.MODELS[0], dev, 8080, 4)
            self.assertEqual((a[a.index("--host") + 1], a[a.index("--cors-origins") + 1]), ("127.0.0.1", "localhost"))
            self.assertIn("--offline", a); self.assertEqual(a[a.index("--gpu-layers") + 1], "0" if dev == "none" else "all")


class Judging(unittest.TestCase):
    OK = M.Result(22, 22, 6, 6, 1.0, 2.0, 2.5)

    def test_verdicts(self):
        self.assertEqual(M.verdict(self.OK), "")
        self.assertIn("right action", M.verdict(self.OK._replace(actions=15)))
        self.assertIn("quiet", M.verdict(self.OK._replace(talk=3)))
        self.assertIn("too slow", M.verdict(self.OK._replace(typical_s=4.5)))
        self.assertIn("too slow", M.verdict(self.OK._replace(slow_s=9)))

    def test_the_wait_grows_with_a_slow_computer_and_stops_at_eight(self):
        self.assertEqual([M.waits(self.OK._replace(longest_s=s)) for s in (0.4, 1.9, 2.9, 4.0, 8.0)], [4, 4, 5, 7, 8])

    def test_the_longest_answer_counts_only_when_it_is_right(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        cases = Path(t.name) / "cases.json"
        cases.write_text(json.dumps({"cases": [{"quick": True, "text": s, "expect": [[["ignore", {}]]]} for s in ("right", "wrong")]}))
        real = M.brain()

        def decide(_post, text, *_a):
            time.sleep(0.02 if text == "right" else 0.2)
            if text == "wrong":
                raise real.Bad("no tool call")
            return [real.Call("ignore", {})]
        with mock.patch.object(M, "CASES", cases), mock.patch.object(real, "decide", decide), mock.patch.object(M, "brain", lambda: real):
            r = M.examine(1, say=lambda *_: None)
        self.assertEqual((r.talk, r.talk_of), (1, 2)); self.assertGreaterEqual(r.slow_s, 0.2); self.assertTrue(0.02 <= r.longest_s < 0.2)

    def test_comparing(self):
        C = M.brain().Call
        two = [[["home", {"command": "~light"}], ["music", {"action": "play"}]]]
        self.assertTrue(M.right(two, [C("home", {"command": "Lights off"}), C("music", {"action": "play", "query": "rain"})]))
        self.assertFalse(M.right(two, [C("home", {"command": "lights off"})]))
        self.assertTrue(M.same(["~egg", "~butter"], ["butter", "eggs"])); self.assertFalse(M.same(["~egg"], ["butter", "eggs"]))
        self.assertFalse(M.same("~rice", None))

    def test_the_cases_only_use_what_the_assistant_offers(self):
        b = M.brain()
        cases = json.loads(M.CASES.read_text())["cases"]
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for c in cases:
            for answer in c["expect"]:
                for name, args in answer:
                    props = b.NAMES[name]["properties"]
                    self.assertLessEqual(set(args), set(props), c["id"])
                    for k, v in args.items():
                        if "enum" in props[k] and not str(v).startswith("~"):
                            self.assertIn(v, props[k]["enum"], c["id"])
        quick = [c for c in cases if c.get("quick")]
        self.assertGreaterEqual(sum(c["expect"] == [[["ignore", {}]]] for c in quick), 5)


class SettingsText(unittest.TestCase):
    NEW = {"enabled": True, "server": "builtin", "port": 8081, "model": "m"}

    def test_only_its_own_section_changes_and_comments_stay(self):
        was = SETTINGS.format(d="/x", port=8080)
        now = M.changed_settings(was, self.NEW)
        self.assertIn("enabled = true                  # keep this comment\n", now)
        self.assertEqual(tomllib.loads(now), tomllib.loads(was) | {"local_model": self.NEW})
        self.assertEqual(M.changed_settings(now, self.NEW), now)

    def test_a_file_without_the_section_or_a_last_line_end(self):
        for was in ("[echo]\nip = \"1\"", "", "[local_model]", "[local_model]\n[tv]\nenabled = false\n"):
            self.assertEqual(tomllib.loads(M.changed_settings(was, self.NEW))["local_model"], self.NEW, was)

    def test_a_layout_it_does_not_understand_is_left_alone(self):
        for was in ('local_model = { enabled = false }\n', 'local_model.enabled = false\n', '[local_model]\nmodel = """a\nb"""\n'):
            with self.assertRaisesRegex(M.Problem, "yourself"):
                M.changed_settings(was, self.NEW)


class Fetching(unittest.TestCase):
    DATA = b"model"

    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.dest = Path(t.name) / "m.gguf"

    def serve(self, data):
        """In place of downloads.fetch, which has tests of its own."""
        return mock.patch.object(M.downloads, "fetch", lambda _url, dest, _sha, _size, say=print: dest.write_bytes(data))

    def get(self):
        M.fetch("https://a.example/x", hashlib.sha256(self.DATA).hexdigest(), len(self.DATA), self.dest, lambda *_: None)

    def test_a_file_that_is_there_is_not_fetched_again(self):
        with self.serve(self.DATA):
            self.get()
        with mock.patch.object(M.downloads, "fetch", side_effect=AssertionError("fetched again")):
            self.get()

    def test_a_failed_download_is_a_message(self):
        with mock.patch.object(M.downloads, "fetch", side_effect=M.downloads.DownloadError("no network")), self.assertRaisesRegex(M.Problem, "no network"):
            self.get()

    def test_unpacking_the_runtime(self):
        folder = self.dest.parent

        def pack(name):
            b = io.BytesIO()
            with tarfile.open(fileobj=b, mode="w:gz") as t:
                i = tarfile.TarInfo(name); i.size, i.mode = 2, 0o755; t.addfile(i, io.BytesIO(b"hi"))
            return b.getvalue()
        for name, ok in (("llama-x/llama-server", True), ("../../llama-server", False), ("llama-x/other", False)):
            data = pack(name)
            with self.serve(data), mock.patch.object(M, "RUNTIME", M.Runtime("t" + str(ok), "https://x/y", hashlib.sha256(data).hexdigest(), len(data))):
                if ok:
                    self.assertTrue(os.access(M.fetch_runtime(folder, lambda *_: None), os.X_OK))
                else:
                    with self.assertRaises(M.Problem):
                        M.fetch_runtime(folder, lambda *_: None)
        self.assertFalse((folder.parent / "llama-server").exists()); self.assertEqual(list((folder / "runtime").glob(".unpack-*")), [])

    def test_every_download_is_pinned(self):
        for sha, source in [(m.sha256, m.source) for m in M.MODELS] + [(M.RUNTIME.sha256, M.RUNTIME.url)]:
            self.assertRegex(sha, r"^[0-9a-f]{64}$"); self.assertRegex(source, r"^https://(huggingface\.co/[^/]+/[^/]+/resolve/[0-9a-f]{40}/|github\.com/.+/releases/download/)")


class Command(unittest.TestCase):
    """`echo_setup.py model` from start to end with the stand-in server."""

    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        (self.d / "bin").mkdir()
        p = self.d / "bin/systemctl"; p.write_text(f'#!/bin/sh\necho "$@" >> "{self.d}/calls"\n'); p.chmod(0o755)
        for name, code in (("adb", 1), ("uv", 1), ("ffmpeg", 1), ("bwrap", 1), ("docker", 0)):  # stand-ins: this test is not about what is installed here
            p = self.d / "bin" / name; p.write_text(f"#!/bin/sh\nexit {code}\n"); p.chmod(0o755)
        self.env(ECHO_ASSISTANT_CONF=str(self.d / "conf"), ECHO_ASSISTANT_UNITS=str(self.d / "units"), PATH=f"{self.d}/bin:" + os.environ["PATH"])
        spec = importlib.util.spec_from_file_location("echo_setup", ROOT / "setup/echo_setup.py")
        self.m = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.m)
        self.go("init")
        self.settings = self.d / "conf/settings.toml"
        self.settings.write_text(SETTINGS.format(d=self.d, port=M.free_port(28080)))
        (self.d / "conf/secrets.env").write_text("HA_TOKEN=test-token-0123456789-abcdefghij\n")
        run = self.d / "data/models/llm/runtime" / M.RUNTIME.tag
        run.mkdir(parents=True)
        server = run / "llama-server"
        server.write_text(FAKE.format(python=sys.executable, cases=str(M.CASES))); server.chmod(0o755)
        self.fetched = []
        for name, value in (("fetch", lambda *a, **k: self.fetched.append(a[3].name)), ("machine", lambda: BIG)):
            p = mock.patch.object(self.m.local_model, name, value); p.start(); self.addCleanup(p.stop)

    def env(self, **kw):
        p = mock.patch.dict(os.environ, kw); p.start(); self.addCleanup(p.stop)

    def go(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["echo_setup.py", *args]), redirect_stdout(out):
            self.m.main()
        return out.getvalue()

    def local(self):
        return self.m.load()[0]["local_model"]

    def test_set_up_install_and_switch_off(self):
        self.env(FAKE_DEVICES="  Vulkan0: NVIDIA GeForce RTX 3060 (12288 MiB, 11800 MiB free)")
        out = self.go("model", "--yes")
        best = M.MODELS[0].id
        self.assertIn("right action 22 of 22; quiet when not addressed 14 of 14", out)
        self.assertEqual((self.local()["enabled"], self.local()["server"], self.local()["model"]), (True, "builtin", best)); self.assertEqual(self.m.load()[1], [])
        self.assertIn("# keep this comment", self.settings.read_text()); self.assertEqual(self.fetched, [best + ".gguf"])
        self.go("install", "--start")
        unit = (self.d / "units/echo-model.service").read_text()
        self.assertIn("--host 127.0.0.1", unit); self.assertIn("--device Vulkan0", unit); self.assertIn(f"warm {self.local()['port']}", unit); self.assertNotRegex(unit, "@[A-Z_]{3,}@")
        env = (self.d / "conf/echo.env").read_text()
        self.assertIn('ECHO_BRAIN="on"', env); self.assertIn(f'ECHO_LOCAL_ENDPOINTS="{self.local()["port"]}:{best}"', env); self.assertIn('ECHO_BRAIN_TIMEOUT_S="4"', env)
        self.assertIn("restart --no-block echo-model.service", (self.d / "calls").read_text())
        self.go("model", "--off"); self.go("install")
        self.assertFalse((self.d / "units/echo-model.service").exists()); self.assertIn('ECHO_BRAIN="off"', (self.d / "conf/echo.env").read_text())

    def test_a_model_that_chooses_badly_or_crashes_is_not_switched_on(self):
        before = self.settings.read_text()
        for mode, word in (("silent", "right action"), ("crash", "cannot load this model")):
            self.env(FAKE_MODE=mode)
            out = self.go("model", "--yes")
            self.assertIn(word, out); self.assertIn("No local model was switched on", out); self.assertIn("The assistant still works", out)
            self.assertEqual(self.settings.read_text(), before); self.assertFalse((self.d / "conf/local-model.json").exists())

    def test_a_weak_computer_is_told_so_and_downloads_no_model(self):
        with mock.patch.object(self.m.local_model, "machine", lambda: M.Machine(3900, 2, True)):
            self.assertIn("not strong enough", self.go("model", "--yes"))
        self.assertEqual(self.fetched, [])

    def test_looking_changes_nothing(self):
        before = {p: p.read_bytes() for p in self.d.rglob("*") if p.is_file() and "__pycache__" not in str(p)}
        self.go("model", "--show")
        self.assertEqual(before, {p: p.read_bytes() for p in self.d.rglob("*") if p.is_file() and "__pycache__" not in str(p)})

    def test_it_asks_before_a_download(self):
        with mock.patch.object(self.m.local_model, "ask", return_value=False):
            self.assertIn("declined", self.go("model"))
        self.assertEqual(self.fetched, [])
        with mock.patch.object(sys, "stdin", io.StringIO("y\n")), self.assertRaisesRegex(self.m.Problem, "--yes"):
            self.go("model")

    def test_a_server_of_your_own_is_left_alone(self):
        self.settings.write_text(self.settings.read_text().replace("enabled = false                  # keep", 'model = "mine"\nenabled = true # keep'))
        before = self.settings.read_text()
        with self.assertRaisesRegex(self.m.Problem, "of your own"):
            self.go("model", "--yes")
        self.assertEqual(self.settings.read_text(), before); self.assertNotIn("echo-model.service", self.m.units_wanted(self.m.load()[0]))

    def test_settings_copied_from_another_computer_are_noticed(self):
        self.settings.write_text(M.changed_settings(self.settings.read_text(), {"enabled": True, "server": "builtin", "model": M.MODELS[0].id}))
        self.assertTrue(any("not set up on this computer" in b for b in self.m.load()[1]))

    def test_a_damaged_note_is_not_used(self):
        for d in ({"model": "x"}, {"model": M.MODELS[0].id, "device": "none; reboot", "threads": 4, "wait_s": 4}, [], {"model": M.MODELS[0].id, "device": "none", "threads": "4", "wait_s": 4}):
            (self.d / "conf/local-model.json").write_text(json.dumps(d))
            self.assertEqual(M.read_note(self.d / "conf"), {})


if __name__ == "__main__":
    unittest.main()
