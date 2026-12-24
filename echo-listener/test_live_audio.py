#!/usr/bin/env python3
"""Tests for echo_live_audio. Run: python3 test_live_audio.py"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_live_audio as la


class Live(unittest.IsolatedAsyncioTestCase):
    async def test_chunks_reach_a_connected_reader_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.sock")
            a = la.LiveAudio(path)
            await a.start()
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            a.feed(b"early")                       # nobody connected: dropped
            reader, writer = await asyncio.open_unix_connection(path)
            while not a.clients:
                await asyncio.sleep(0.01)
            a.feed(b"hello")
            self.assertEqual(await asyncio.wait_for(reader.read(100), 2), b"hello")
            writer.close()
            while a.clients:
                await asyncio.sleep(0.01)
            a.close()

    async def test_stale_socket_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.sock")
            first = la.LiveAudio(path)
            await first.start()
            second = la.LiveAudio(path)
            await second.start()
            _r, w = await asyncio.open_unix_connection(path)
            while not second.clients:
                await asyncio.sleep(0.01)
            w.close()
            while second.clients:
                await asyncio.sleep(0.01)
            first.close()
            second.close()


if __name__ == "__main__":
    unittest.main()
