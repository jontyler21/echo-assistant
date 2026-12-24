#!/usr/bin/env python3
"""Minimal Wyoming TTS server for the tts-lab engines (CPU only).

Speaks the same Wyoming protocol as wyoming-piper (describe/info, synthesize ->
audio-start/audio-chunk/audio-stop), so the Claude bridge can use it by
setting PIPER_PORT=10201, and Home Assistant can add it as a Wyoming service.

  venv/bin/python -I wyoming_tts_server.py --engine kokoro --voice af_heart
  venv-pocket/bin/python -I wyoming_tts_server.py --engine pocket --voice alba
  venv/bin/python -I wyoming_tts_server.py --engine piper --voice en_US-lessac-high

Binds 127.0.0.1:10201 by default. Models are loaded from tts-lab/models only;
HF_HUB_OFFLINE=1 is forced so nothing is downloaded at run time.
"""
import argparse
import asyncio
import importlib.util
import logging
import os
from functools import partial
from pathlib import Path

LAB = Path(__file__).resolve().parent
os.environ["HF_HUB_OFFLINE"] = "1"

# render.py holds the engine loaders; load it by explicit path (python -I safe).
_spec = importlib.util.spec_from_file_location("tts_render", LAB / "render.py")
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)

import numpy as np  # noqa: E402
from wyoming.audio import AudioChunk, AudioStart, AudioStop  # noqa: E402
from wyoming.error import Error  # noqa: E402
from wyoming.event import Event  # noqa: E402
from wyoming.info import Attribution, Describe, Info, TtsProgram, TtsVoice  # noqa: E402
from wyoming.server import AsyncEventHandler, AsyncServer  # noqa: E402
from wyoming.tts import Synthesize  # noqa: E402

log = logging.getLogger("wyoming-tts-lab")
CHUNK_SAMPLES = 2048


class Handler(AsyncEventHandler):
    def __init__(self, info: Info, synth, lock: asyncio.Lock, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.info = info
        self.synth = synth
        self.lock = lock

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event(self.info.event())
            return True
        if not Synthesize.is_type(event.type):
            return True
        text = Synthesize.from_event(event).text.strip()
        try:
            async with self.lock:
                audio, rate = await asyncio.get_running_loop().run_in_executor(None, self.synth, text)
        except Exception as e:  # report to client instead of dropping the connection
            log.exception("synthesis failed")
            await self.write_event(Error(text=str(e), code=type(e).__name__).event())
            return False
        # light peak normalisation only (keep dynamics), 16-bit mono PCM
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        if peak > 0.98:
            audio = audio * (0.98 / peak)
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
        await self.write_event(AudioStart(rate=rate, width=2, channels=1).event())
        for i in range(0, len(pcm), CHUNK_SAMPLES):
            await self.write_event(AudioChunk(rate=rate, width=2, channels=1,
                                              audio=pcm[i:i + CHUNK_SAMPLES].tobytes()).event())
        await self.write_event(AudioStop().event())
        log.info("synthesized %d chars -> %.1fs audio", len(text), len(pcm) / rate)
        return False  # one request per connection, like the bridge expects


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True, choices=["kokoro", "pocket", "piper"])
    ap.add_argument("--voice", required=True)
    ap.add_argument("--uri", default="tcp://127.0.0.1:10201")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)

    if args.engine == "piper":
        synth = render.make_piper(args.voice)
    else:
        synth = getattr(render, f"make_{args.engine}")(args.voice)
    synth("Ready.")  # warm up so the first real request is fast

    attribution = Attribution(name="tts-lab", url="file://" + str(LAB))
    info = Info(tts=[TtsProgram(
        name=f"tts-lab-{args.engine}", attribution=attribution, installed=True,
        description=f"{args.engine} (local, CPU)", version="1",
        voices=[TtsVoice(name=args.voice, attribution=attribution, installed=True,
                         description=f"{args.engine} {args.voice}", version=None,
                         languages=["en-us" if not args.voice.startswith("b") else "en-gb"])],
    )])
    lock = asyncio.Lock()
    server = AsyncServer.from_uri(args.uri)
    log.info("ready on %s (%s/%s)", args.uri, args.engine, args.voice)
    await server.run(partial(Handler, info, synth, lock))


if __name__ == "__main__":
    asyncio.run(main())
