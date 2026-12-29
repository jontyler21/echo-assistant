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
from unittest import mock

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


def load_bridge():
    spec = importlib.util.spec_from_file_location("claude_bridge_under_test", SRC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


B = load_bridge()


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


class LongPolls(unittest.IsolatedAsyncioTestCase):
    """The pages and the listener ask "anything new since <seq>?": the answer waits for a change, for at most `wait` seconds."""

    async def asyncSetUp(self):
        mode("ok")
        self.B = B = load_bridge()         # its own copy: the bridge serves one event loop, and every test here has a new one
        self.pages = TestClient(TestServer(B.create_app()))
        local = B.web.Application()
        local.router.add_post("/api/voice_state", B.post_voice_state)
        local.router.add_get("/api/voice_tap", B.get_voice_tap)
        local.router.add_post("/api/kitchen", B.post_kitchen)
        local.router.add_get("/api/kitchen_cmd", B.get_kitchen_cmd)
        self.local = TestClient(TestServer(local))
        for c in (self.pages, self.local):
            await c.start_server()
            self.addAsyncCleanup(c.close)

    async def get(self, client, path, **query):
        r = await client.get(path, params=query)
        self.assertEqual(r.status, 200)
        return r, await r.json()

    async def wakes(self, client, path, change, polls=2):
        """Every waiting poll of `path` is answered as soon as `change` happens. -> one of the answers"""
        _, before = await self.get(client, path)
        waiting = [asyncio.ensure_future(self.get(client, path, since=before["seq"], wait="20")) for _ in range(polls)]
        await asyncio.sleep(0.2)
        self.assertFalse(any(w.done() for w in waiting), path)
        await change()
        answers = await asyncio.wait_for(asyncio.gather(*waiting), 5)
        return answers[0][1]

    async def test_voice_state(self):
        for state in ("wake", "idle"):          # twice: the second change must wake a new wait, not find the first one's signal
            got = await self.wakes(self.pages, "/api/voice_state", lambda: self.local.post("/api/voice_state", json={"state": state}))
            self.assertEqual(got["state"], state)

    async def test_voice_state_attention(self):
        async def change():
            loop = asyncio.ensure_future(self.B._attention_loop())
            await asyncio.sleep(0.5)
            loop.cancel()
        with mock.patch.multiple(self.B, SESSIONS_ON=True, _attn={}, _attention_mod=mock.Mock(scan=lambda sessions: {s["name"]: "ask" for s in sessions})):
            got = await self.wakes(self.pages, "/api/voice_state", change)
        self.assertEqual(got["attention"], ["one"])

    async def test_now_playing(self):
        def next_track():
            self.B._np.seq += 1
            self.B._np.view = dict(self.B._np.view, title=f"Track {self.B._np.seq}")
            return True

        async def change():
            loop = asyncio.ensure_future(self.B._now_playing_loop())
            await asyncio.sleep(0.2)
            loop.cancel()
        with mock.patch.object(self.B._np, "poll_once", next_track):
            for _ in range(2):
                got = await self.wakes(self.pages, "/api/now_playing", change)
                self.assertEqual(got["title"], f"Track {got['seq']}")

    async def test_kitchen_and_its_buttons(self):
        got = await self.wakes(self.pages, "/api/kitchen", lambda: self.local.post("/api/kitchen", json={"state": {"on": True, "step": 3}}))
        self.assertEqual(got["state"], {"on": True, "step": 3})
        for cmd in ("next", "back"):
            got = await self.wakes(self.local, "/api/kitchen_cmd", lambda: self.pages.post("/api/kitchen_cmd", json={"cmd": cmd}))
            self.assertEqual([c["cmd"] for c in got["cmds"]], [cmd])

    async def test_tap(self):
        got = await self.wakes(self.local, "/api/voice_tap", lambda: self.pages.post("/api/voice_tap", json={}))
        self.assertEqual(got["seq"], self.B._tap["seq"])

    async def test_answers_without_a_change(self):
        for client, path in ((self.pages, "/api/voice_state"), (self.pages, "/api/now_playing"), (self.pages, "/api/kitchen"),
                             (self.local, "/api/voice_tap"), (self.local, "/api/kitchen_cmd")):
            r, now = await self.get(client, path)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store" if client is self.pages else None, path)
            seq = str(now["seq"])
            for query, least, most in (({"since": seq, "wait": "0.3"}, 0.3, 5), ({"since": seq, "wait": "-5"}, 0, 5), ({"since": seq}, 0, 5),
                                       ({"since": "999", "wait": "20"}, 0, 5), ({"since": "x", "wait": "20"}, 0, 5),
                                       ({"since": seq, "wait": "x"}, 0, 5)):
                t0 = time.monotonic()
                _, again = await self.get(client, path, **query)
                took = time.monotonic() - t0
                self.assertEqual(again["seq"], now["seq"], (path, query))
                self.assertTrue(least <= took < most, (path, query, took))


if __name__ == "__main__":
    unittest.main()
