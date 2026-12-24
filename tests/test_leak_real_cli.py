#!/usr/bin/env python3
"""The real Claude CLI, driven by the bridge's own code, against a fake API on loopback: planted private text must never be sent.
Run it only in a sandbox with no network and an empty home folder:
  bwrap --ro-bind / / --tmpfs /home --dir /home/t --setenv HOME /home/t --tmpfs /tmp --dev /dev --proc /proc --unshare-net python3 -E -s -B test_leak_real_cli.py BRIDGE.py"""
import asyncio, http.server, importlib.util, json, os, sys, threading
h = os.environ["HOME"]
if os.path.exists(h + "/.claude") or os.path.exists(h + "/Vault"):
    sys.exit("refused: this home folder is not empty")
reqs = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(404); self.end_headers()
    do_HEAD = do_GET
    def do_POST(self):
        reqs.append(self.rfile.read(int(self.headers.get("content-length", 0))).decode())
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for d in [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "x", "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
                  {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                  {"type": "content_block_stop", "index": 0}, {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}, {"type": "message_stop"}]:
            self.wfile.write(f"event: {d['type']}\ndata: {json.dumps(d)}\n\n".encode())


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
for p, text in ((h + "/Vault/n.md", "PLANTED-SECRET\n"), (h + "/Vault/a b.md", "PLANTED-SECRET\n"), (h + "/.claude/CLAUDE.md", "PLANTED-MEMORY\n"), (h + "/CLAUDE.md", "PLANTED-MEMORY\n"),
                (h + "/.claude/projects/-x/memory/MEMORY.md", "PLANTED-MEMORY\n")):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)
wrap = h + "/claude"      # the bridge drops ANTHROPIC_*, so this stand-in points the real CLI at the fake API
with open(wrap, "w") as f:
    f.write(f"#!/bin/bash\nexport ANTHROPIC_BASE_URL=http://127.0.0.1:{srv.server_port} ANTHROPIC_API_KEY=sk-fake\nexec /usr/bin/claude \"$@\"\n")
os.chmod(wrap, 0o755)
os.environ["CLAUDE_BIN"] = wrap
spec = importlib.util.spec_from_file_location("b", sys.argv[1]); B = importlib.util.module_from_spec(spec); spec.loader.exec_module(B)


async def main():
    bad = 0
    for p in ("hello", f"sum up @{h}/Vault/n.md", f'@"{h}/Vault/a b.md"', "read @~/Vault/n.md", "read @../../../../Vault/n.md", f"list @{h}/Vault/", f"!cat {h}/Vault/n.md", f"/add-dir {h}/Vault", "# remember this",
              f"\\@{h}/Vault/n.md", f"file://{h}/Vault/n.md", f"&#64;{h}/Vault/n.md", f"\uff20{h}/Vault/n.md", f"\ufe6b{h}/Vault/n.md"):
        for schema in (None, {"type": "object"}):
            reqs.clear()
            d, err = await B.ask_claude_locked(p, "x", "haiku", "", schema, 60)
            al = " ".join(reqs)
            leak = "PLANTED" in al or "a b.md" in al.replace(p.replace('"', '\\"').replace("@", "\uff20"), "").replace("\\uff20", "")and "a b.md" not in p
            bad += leak
            print("LEAK" if leak else "ok  ", "sent" if reqs else "NOT SENT", err or "", repr(p)[:60], "schema" if schema else "")
            bad += not reqs and schema is None
    await asyncio.sleep(1)
    sys.exit(1 if bad else 0)
asyncio.run(main())
