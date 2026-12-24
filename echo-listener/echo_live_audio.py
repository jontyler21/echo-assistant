#!/usr/bin/env python3
"""Live mic audio for the phone remote's camera view. The listener offers its mic chunks (16 kHz mono s16le) on a
private Unix socket in the user's runtime directory; nothing is sent unless something is connected, and nothing is
stored. phone_remote.py connects only while a phone has a live camera grant. ECHO_LIVE_AUDIO=off turns it off.
"""
from __future__ import annotations

import asyncio
import os
import stat

PATH = os.environ.get("ECHO_LIVE_SOCK",
                      os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "echo-live-audio.sock"))
MAX_BEHIND = 64000   # 2 s: a slow reader loses audio, it never makes the listener wait or grow


def enabled():
    return os.environ.get("ECHO_LIVE_AUDIO", "on").lower() not in ("off", "0", "false", "no")


class LiveAudio:
    def __init__(self, path=PATH, log=lambda m: None):
        self.path, self.log, self.clients, self.server = path, log, set(), None

    async def start(self):
        try:
            if stat.S_ISSOCK(os.stat(self.path).st_mode):
                os.unlink(self.path)    # left over from the last run
        except FileNotFoundError:
            pass
        self.server = await asyncio.start_unix_server(self._client, self.path)
        os.chmod(self.path, 0o600)

    async def _client(self, reader, writer):
        self.clients.add(writer)
        self.log("live audio: listener connected")
        try:
            while await reader.read(1024):
                pass
        except OSError:
            pass
        finally:
            self.clients.discard(writer)
            writer.close()
            self.log("live audio: listener left")

    def feed(self, chunk):
        for w in self.clients:
            if not w.is_closing() and w.transport.get_write_buffer_size() < MAX_BEHIND:
                w.write(chunk)

    def close(self):
        if self.server is not None:
            self.server.close()
        for w in list(self.clients):
            w.close()
