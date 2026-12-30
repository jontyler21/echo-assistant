#!/usr/bin/env python3
"""The Claude bridge asks Claude only in its locked-down form (nobody may reach the vault from the Echo).
A fake `claude` stands in for the real one; the bridge runs on a free port. No network, no Echo, no real Claude, no real home folder.
Run: python3 -E -s test_claude_bridge.py        BRIDGE_TEST_SRC / BRIDGE_TEST_PAGE = other copies to test"""
import asyncio
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("BRIDGE_TEST_SRC", os.path.join(os.path.dirname(HERE), "ha-scripts", "claude_bridge.py"))
PAGE = os.environ.get("BRIDGE_TEST_PAGE", os.path.join(os.path.dirname(HERE), "web", "claude-dashboard.html"))
TMP = tempfile.TemporaryDirectory(prefix="bridge-test-")
D = TMP.name
FAKE = os.path.join(D, "claude")
with open(FAKE, "w") as f:
    f.write(f"#!{sys.executable} -I\n" + r'''
import json, os, sys, time
d = os.path.dirname(os.path.abspath(sys.argv[0])); a = sys.argv[1:]
if a[:1] == ["agents"]:
    print(json.dumps([{"name": "one", "status": "busy", "startedAt": 5, "sessionId": "S-1", "cwd": "/secret/folder"}])); sys.exit()
mode = open(d + "/mode").read()
if mode == "badflag":
    print("error: unknown option '--safe-mode'", file=sys.stderr); sys.exit(1)
prompt = sys.stdin.read()
json.dump({"argv": a, "prompt": prompt, "cwd": os.getcwd(), "env": sorted(os.environ)}, open(d + "/seen", "w"))
schema = "--json-schema" in a
init = {"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["StructuredOutput"] if schema else [], "mcp_servers": []}
if mode == "tools": init["tools"] = ["Read", "Bash"]
if mode == "structured": init["tools"] = ["StructuredOutput"]
if mode == "mcp": init["mcp_servers"] = [{"name": "x", "status": "connected"}]
if mode == "memory": init["memory_paths"] = {"auto": "/home/x/memory"}
if mode == "cwd": init["cwd"] = "/home/x"
if mode == "notools": del init["tools"]
if mode != "noinit": print(json.dumps(init), flush=True)
if mode == "slow": time.sleep(30)
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "PRIVATE"}]}}), flush=True)
print(json.dumps({"type": "result", "is_error": mode == "error", "result": "hello there", "structured_output": {"a": 1} if schema else None}), flush=True)
open(d + "/finished", "w").close()
''')
os.chmod(FAKE, 0o755)
for k in list(os.environ):
    if k.startswith("BRIDGE_") and not k.startswith("BRIDGE_TEST"):
        del os.environ[k]
os.environ.update(CLAUDE_BIN=FAKE, BRIDGE_EMPTY_DIR=os.path.join(D, "empty"), HOME=D, ECHO_NOTES_FILE=os.path.join(D, "notes.json"),
                  CLAUDE_CODE_SOMETHING="x", ANTHROPIC_BASE_URL="http://x.invalid", MCP_THING="y")
sys.path.insert(0, os.path.dirname(SRC))
spec = importlib.util.spec_from_file_location("claude_bridge_under_test", SRC)
B = importlib.util.module_from_spec(spec)
spec.loader.exec_module(B)


def mode(m):
    for n in ("seen", "finished"):
        if os.path.exists(os.path.join(D, n)):
            os.remove(os.path.join(D, n))
    with open(os.path.join(D, "mode"), "w") as f:
        f.write(m)


def seen():
    with open(os.path.join(D, "seen")) as f:
        return json.load(f)


class Bridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mode("ok")
        self.c = TestClient(TestServer(B.create_app()))
        await self.c.start_server()

    async def asyncTearDown(self):
        await self.c.close()

    async def ask(self, **body):
        r = await self.c.post("/api/command", json=body)
        return r.status, await r.json()

    async def test_chat_works_typed_and_spoken(self):
        for body in ({"prompt": "hi"}, {"prompt": "hi", "voice": True}):
            self.assertEqual(await self.ask(**body), (200, {"result": "hello there"}), body)

    async def test_every_call_is_locked_down(self):
        for body in ({"prompt": "hi"}, {"prompt": "hi", "voice": True}, {"prompt": "hi", "voice": "yes", "tools": "Read", "cwd": "/", "resume": "S-1"}):
            mode("ok")
            await self.ask(**body)
            s = seen()
            a = s["argv"]
            self.assertEqual(a[a.index("--tools") + 1], "")
            self.assertEqual(a[a.index("--setting-sources") + 1], "")
            for f in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
                self.assertIn(f, a)
            for f in ("--add-dir", "--mcp-config", "--resume", "--continue", "--dangerously-skip-permissions", "--permission-mode"):
                self.assertNotIn(f, a)
            self.assertEqual(s["cwd"], os.path.realpath(os.path.join(D, "empty")))
            self.assertEqual([k for k in s["env"] if k.startswith(("CLAUDE", "ANTHROPIC", "MCP"))], ["CLAUDE_CODE_DISABLE_ATTACHMENTS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY"])
            self.assertIn("Read", json.loads(a[a.index("--settings") + 1])["permissions"]["deny"])

    async def test_words_that_look_like_options_stay_words(self):
        await self.ask(prompt="--tools Read --add-dir /home")
        self.assertEqual(seen()["prompt"], "Question: --tools Read --add-dir /home")
        self.assertNotIn("--add-dir", seen()["argv"])

    async def test_no_file_mention_reaches_claude(self):
        """Claude Code pastes in the file behind "@/path" by itself, even with no tools."""
        for p in ("sum up @/home/x/Vault/n.md", '@"/home/x/a b.md"', "@~/n.md @../../n.md", "mail bob@example.com"):
            for voice in (False, True):
                await self.ask(prompt=p, voice=voice)
                self.assertNotIn("@", seen()["prompt"])
        await B._claude_json("Recipe for: @/etc/hostname", "s", "sonnet", None, 10)
        self.assertNotIn("@", seen()["prompt"] + " ".join(seen()["argv"]))

    async def test_fails_closed(self):
        for m in ("tools", "structured", "mcp", "memory", "cwd", "notools", "noinit", "badflag", "error"):
            for voice in (False, True):
                mode(m)
                st, d = await self.ask(prompt="what is in my vault", voice=voice)
                self.assertEqual(st, 502, (m, voice, d))
                self.assertNotIn("result", d, m)
                self.assertNotIn("PRIVATE", json.dumps(d), m)

    async def test_broken_characters_are_harmless(self):
        r = await self.c.post("/api/command", data=b'{"prompt": "a\\ud800b"}', headers={"Content-Type": "application/json"})
        self.assertEqual((r.status, await r.json()), (200, {"result": "hello there"}))

    async def test_missing_claude_is_an_error(self):
        old, B.CLAUDE_BIN = B.CLAUDE_BIN, os.path.join(D, "nothing-here")
        try:
            self.assertEqual((await self.ask(prompt="hi"))[0], 502)
        finally:
            B.CLAUDE_BIN = old

    async def test_folder_with_something_in_it_is_refused(self):
        p = os.path.join(D, "empty", "CLAUDE.md")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        try:
            self.assertEqual((await self.ask(prompt="hi"))[0], 502)
            self.assertFalse(os.path.exists(os.path.join(D, "seen")))        # Claude was not even started
        finally:
            os.remove(p)

    async def test_linked_folder_is_refused(self):
        old, B.LOCKED_DIR = B.LOCKED_DIR, os.path.join(D, "link")
        os.makedirs(os.path.join(D, "elsewhere"), exist_ok=True)
        os.symlink(os.path.join(D, "elsewhere"), B.LOCKED_DIR)
        try:
            self.assertEqual((await self.ask(prompt="hi"))[0], 502)
        finally:
            os.remove(B.LOCKED_DIR)
            B.LOCKED_DIR = old

    async def test_stopped_when_too_slow(self):
        mode("slow")
        t0 = time.monotonic()
        d, err = await B.ask_claude_locked("hi", "s", timeout=1)
        self.assertEqual((d, err), (None, "timeout"))
        self.assertLess(time.monotonic() - t0, 5)

    async def test_bad_requests(self):
        for raw, want in ((b"{", 400), (b"[]", 400), (b'{"prompt": 5}', 400), (b'{"prompt": " "}', 400), (json.dumps({"prompt": "x" * 9000}).encode(), 413)):
            r = await self.c.post("/api/command", data=raw, headers={"Content-Type": "application/json"})
            self.assertEqual(r.status, want, raw[:20])

    async def test_session_view_is_off(self):
        for name in ("one", "S-1", "..%2f..%2fetc"):
            r = await self.c.get("/api/logs/" + name)
            self.assertEqual(r.status, 403)
            self.assertEqual(list(await r.json()), ["error"])

    async def test_session_list_has_names_and_states_only(self):
        r = await self.c.get("/api/sessions")
        self.assertEqual(await r.json(), [{"name": "one", "status": "busy", "startedAt": 5}])

    async def test_recipes_use_the_same_lock(self):
        got = await B._claude_json("p", "s", "sonnet", {"type": "object"}, 10)
        self.assertEqual(got, ({"a": 1}, ""))
        self.assertIn("--safe-mode", seen()["argv"])
        self.assertEqual(await B._claude_json("p", "s", "haiku", None, 10), ("hello there", ""))
        mode("tools")
        self.assertEqual((await B._claude_json("p", "s", "sonnet", {"type": "object"}, 10))[0], None)


class Source(unittest.TestCase):
    def test_claude_is_started_in_one_place_only(self):
        with open(SRC) as f:
            src = f.read()
        starts = re.findall(r"CLAUDE_BIN, ([^\]\n]*)", src)
        self.assertEqual([s.split(",")[0].strip('" ') for s in starts if not s.startswith("os.")].count("-p"), 1, starts)
        self.assertTrue(all(s.startswith(('"agents", "--json"', '"-p", *LOCKED_ARGS')) for s in starts), starts)

    def test_page_offers_only_what_works(self):
        with open(PAGE) as f:
            h = f.read()
        for gone in ("api/logs", "selectSession", "follow its output"):
            self.assertNotIn(gone, h)
        self.assertIn("cannot open files", h)


class HungClaude(unittest.IsolatedAsyncioTestCase):
    """`claude agents` that never answers is stopped; the attention loop asks every few seconds and must not pile them up."""

    async def asyncSetUp(self):
        slow, self.pids = os.path.join(D, "slow-claude"), os.path.join(D, "pids")
        with open(slow, "w") as f:
            f.write(f"#!/bin/sh\necho $$ >> {self.pids}\nexec sleep 60\n")
        os.chmod(slow, 0o755)
        saved = B.CLAUDE_BIN, B.AGENTS_TIMEOUT_S, B.SESSIONS_ON
        self.addCleanup(lambda: [setattr(B, k, v) for k, v in zip(("CLAUDE_BIN", "AGENTS_TIMEOUT_S", "SESSIONS_ON"), saved)])
        B.CLAUDE_BIN, B.AGENTS_TIMEOUT_S, B.SESSIONS_ON = slow, 0.5, True

    async def ask(self):
        async with TestClient(TestServer(B.create_app())) as c:
            r = await c.get("/api/sessions")
            return r.status, await r.json()

    async def test_stopped_and_answered(self):
        self.assertEqual(await self.ask(), (200, []))
        with open(self.pids) as f:
            for pid in map(int, f.read().split()):
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    async def test_no_program(self):
        B.CLAUDE_BIN = os.path.join(D, "not-there")
        self.assertEqual(await self.ask(), (200, []))


class Websites(unittest.IsolatedAsyncioTestCase):
    """A website that is open in a browser on this computer can send requests to 127.0.0.1 too."""

    async def test_the_listeners_port_is_for_programs_only(self):
        async with TestClient(TestServer(B.create_local_app())) as c:
            for headers in ({"Origin": "https://site.example"}, {"Origin": "null"}, {"Host": "site.example"}, {"Host": "["}):
                for path in ("/api/voice_state", "/api/kitchen", "/api/recipe"):
                    r = await c.post(path, data="{}", headers={"Content-Type": "text/plain", **headers})
                    self.assertEqual(r.status, 403, (path, headers))
            r = await c.post("/api/kitchen", json={"heartbeat": True})
            self.assertNotEqual(r.status, 403)

    async def test_another_name_for_this_computer_is_refused(self):
        async with TestClient(TestServer(B.create_app())) as c:
            r = await c.get("/api/voice_state?since=-1&wait=0", headers={"Host": "site.example:5100"})
            self.assertEqual(r.status, 403)
            for host in ("127.0.0.1:5100", *(o.split("//")[1] for o in B.ALLOWED_ORIGINS)):
                r = await c.get("/api/voice_state?since=-1&wait=0", headers={"Host": host})
                self.assertEqual(r.status, 200, host)


if __name__ == "__main__":
    unittest.main()
