#!/usr/bin/env python3
"""Smoke test for the wake-score patch. Nothing is recorded; all audio is Kokoro TTS made in memory.

Feeds the same synthetic clips to two throwaway containers of the pinned image, one stock (default port 10402)
and one with the patched handler.py mounted (default port 10401), and checks:
  1. both detect (or do not detect) on every clip, at the same stream timestamp (behaviour unchanged);
  2. the patched Detection event carries "score" > threshold (0.5) and "score_max_since_last" as a float
     in [0, 1];
  3. the stock event has no score fields.
Start the two test containers first (the stock image, and the same image with handler.py mounted), then:
  python3 -I smoke_test.py [--orig-port 10402] [--patch-port 10401]
Exit 0 = pass.
"""
import argparse
import array
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "echo-listener"))
import echo_listener as L   # noqa: E402


def to16k(wav24: bytes, gain: float) -> bytes:
    a = array.array("h", wav24[44:])
    out = array.array("h", (max(-32768, min(32767, int(a[i * 3 // 2] * gain))) for i in range(len(a) * 2 // 3)))
    return out.tobytes()


async def run(port, pcm):
    r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    try:
        await L.wy_send(w, "detect", {"names": ["hey_jarvis"]})
        await L.wy_send(w, "audio-start", L.AUDIO_FMT)
        got = asyncio.ensure_future(L.wy_recv(r))
        fed = 0
        for i in range(0, len(pcm), L.CHUNK_BYTES):
            await L.wy_send(w, "audio-chunk", dict(L.AUDIO_FMT, timestamp=int(fed * 1000 / L.RATE)),
                            pcm[i:i + L.CHUNK_BYTES])
            fed += L.CHUNK
            await asyncio.sleep(0.005)
            if got.done():
                break
        await L.wy_send(w, "audio-stop")
        try:
            t, d, _ = await asyncio.wait_for(asyncio.shield(got), 2.0)
        except asyncio.TimeoutError:
            return None
        return d if t == "detection" else None
    finally:
        w.close()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--orig-port", type=int, default=10402)
    ap.add_argument("--patch-port", type=int, default=10401)
    a = ap.parse_args()
    silence = bytes(2 * L.RATE)             # 1 s
    clips = {}
    wake = await L.synthesize("Hey Jarvis!")
    other = await L.synthesize("What time is the game on tonight?")
    near = await L.synthesize("Hey Travis, are you coming?")
    for g in (1.0, 0.3, 0.1):
        clips[f"wake x{g}"] = silence + to16k(wake, g) + silence
    clips["other sentence"] = silence + to16k(other, 1.0) + silence
    clips["near word"] = silence + to16k(near, 1.0) + silence
    fails = 0
    for name, pcm in clips.items():
        o = await run(a.orig_port, pcm)
        p = await run(a.patch_port, pcm)
        same = (o is None) == (p is None) and (o is None or o.get("timestamp") == p.get("timestamp"))
        ok = same
        if p is not None:
            s, m = p.get("score"), p.get("score_max_since_last")
            ok = ok and isinstance(s, float) and 0.5 < s <= 1.0 and isinstance(m, float) and 0.0 <= m <= 1.0
        if o is not None:
            ok = ok and "score" not in o
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name:15s} stock={None if o is None else o.get('timestamp')} "
              f"patched={None if p is None else {k: p.get(k) for k in ('timestamp', 'score', 'score_max_since_last')}}")
    print("PASS" if not fails else f"{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
