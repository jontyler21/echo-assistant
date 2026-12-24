#!/usr/bin/env python3
"""Render the same test sentences with every candidate voice.

Usage (from any directory):
  nice -n 10 tts-lab/venv/bin/python -I tts-lab/render.py            # baseline + piper + kokoro
  nice -n 10 tts-lab/venv-pocket/bin/python -I tts-lab/render.py pocket   # Pocket TTS voices

Writes samples/<voice>/N.wav (16-bit mono, native rate) normalised to a common
RMS (-20 dBFS, peak-limited to -1 dBFS) and samples/<voice>/label.wav
("Voice A", ...). Prints synthesis time per sentence and real-time factor.
CPU only; thread count capped by TTS_THREADS (default 4).
"""
import asyncio
import json
import os
import sys
import time
import wave
from pathlib import Path

import numpy as np

LAB = Path(__file__).resolve().parent
MODELS = Path(os.environ.get("TTS_MODELS_DIR") or LAB / "models")
SAMPLES = LAB / "samples"
THREADS = int(os.environ.get("TTS_THREADS", "4"))
os.environ.setdefault("OMP_NUM_THREADS", str(THREADS))
os.environ["HF_HOME"] = str(MODELS / "hf")  # force: keep model downloads inside the lab

SENTENCES = [
    "Done. I've turned off the kitchen lights.",
    "It's 3:45 in the afternoon, and the high today is 62 degrees.",
    "Your package from Amazon was delivered to the front porch about twenty minutes ago. "
    "I'd bring it in soon, because rain is expected to start around five o'clock.",
    "Alice called while you were out. Do you want me to remind you to call her back after dinner?",
]

# voice id -> (engine, args). Order = letter on play_all (A, B, C ...).
VOICES = {
    "ryan-high": ("wyoming", {"host": "127.0.0.1", "port": 10200}),  # current live baseline
    "piper-lessac-high": ("piper", {"model": "en_US-lessac-high"}),
    "piper-hfc_female-medium": ("piper", {"model": "en_US-hfc_female-medium"}),
    "kokoro-af_heart": ("kokoro", {"voice": "af_heart"}),
    "kokoro-am_michael": ("kokoro", {"voice": "am_michael"}),
    "kokoro-bf_emma": ("kokoro", {"voice": "bf_emma"}),
    "pocket-alba": ("pocket", {"voice": "alba"}),
    "pocket-michael": ("pocket", {"voice": "michael"}),
}

TARGET_RMS = 10 ** (-20 / 20)
PEAK = 10 ** (-1 / 20)


def normalise(x: np.ndarray) -> np.ndarray:
    x = x.astype(np.float32)
    rms = float(np.sqrt(np.mean(x ** 2))) or 1e-9
    x = x * (TARGET_RMS / rms)
    peak = float(np.max(np.abs(x))) or 1e-9
    if peak > PEAK:
        x = x * (PEAK / peak)
    return x


def write_wav(path: Path, audio: np.ndarray, rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


# ---- engines: each returns a function text -> (float32 audio, rate) ----

def make_wyoming(host, port):
    async def synth(text):
        r, w = await asyncio.open_connection(host, port)
        hdr = json.dumps({"type": "synthesize", "data": {"text": text}, "payload_length": 0})
        w.write(hdr.encode() + b"\n")
        await w.drain()
        rate, chunks = 22050, []
        while True:
            msg = json.loads(await r.readline())
            data = msg.get("data") or {}
            if msg.get("data_length"):
                data.update(json.loads(await r.readexactly(msg["data_length"])))
            payload = await r.readexactly(msg["payload_length"]) if msg.get("payload_length") else b""
            if msg["type"] == "audio-start":
                rate = data.get("rate", rate)
            elif msg["type"] == "audio-chunk":
                chunks.append(payload)
            elif msg["type"] == "audio-stop":
                break
            elif msg["type"] == "error":
                raise RuntimeError(data)
        w.close()
        return np.frombuffer(b"".join(chunks), "<i2").astype(np.float32) / 32768, rate

    return lambda text: asyncio.run(synth(text))


def make_piper(model):
    from piper import PiperVoice

    voice = PiperVoice.load(str(MODELS / "piper" / f"{model}.onnx"))

    def synth(text):
        parts = [c.audio_float_array for c in voice.synthesize(text)]
        return np.concatenate(parts), voice.config.sample_rate

    return synth


_kokoro = None


def make_kokoro(voice):
    global _kokoro
    import onnxruntime as ort
    from kokoro_onnx import Kokoro

    if _kokoro is None:
        so = ort.SessionOptions()
        so.intra_op_num_threads = THREADS
        so.inter_op_num_threads = 1
        sess = ort.InferenceSession(
            str(MODELS / "kokoro" / os.environ.get("KOKORO_MODEL", "kokoro-v1.0.onnx")),
            so, providers=["CPUExecutionProvider"])
        _kokoro = Kokoro.from_session(sess, str(MODELS / "kokoro" / "voices-v1.0.bin"))
    lang = "en-gb" if voice.startswith("b") else "en-us"
    return lambda text: _kokoro.create(text, voice=voice, speed=1.0, lang=lang)


_pocket = None


def make_pocket(voice):
    global _pocket
    import torch
    from pocket_tts import TTSModel

    torch.set_num_threads(THREADS)
    if _pocket is None:
        _pocket = TTSModel.load_model()
    state = _pocket.get_state_for_audio_prompt(voice)

    def synth(text):
        audio = _pocket.generate_audio(state, text)
        return audio.detach().cpu().numpy().astype(np.float32).reshape(-1), _pocket.sample_rate

    return synth


ENGINES = {"wyoming": make_wyoming, "piper": make_piper, "kokoro": make_kokoro, "pocket": make_pocket}


def main():
    wanted_engines = set(sys.argv[1:]) or {"wyoming", "piper", "kokoro"}
    letters = {v: chr(ord("A") + i) for i, v in enumerate(VOICES)}
    for name, (engine, args) in VOICES.items():
        if engine not in wanted_engines:
            continue
        synth = ENGINES[engine](**args)
        synth("Warm up.")  # first call loads/compiles; not timed
        out = SAMPLES / name
        audio, rate = synth(f"Voice {letters[name]}.")
        write_wav(out / "label.wav", normalise(audio), rate)
        for i, text in enumerate(SENTENCES, 1):
            t0 = time.perf_counter()
            audio, rate = synth(text)
            dt = time.perf_counter() - t0
            dur = len(audio) / rate
            write_wav(out / f"{i}.wav", normalise(audio), rate)
            print(f"{name:26s} s{i} words={len(text.split()):2d} synth={dt:5.2f}s "
                  f"audio={dur:5.2f}s rtf={dt / dur:4.2f} rate={rate}", flush=True)


if __name__ == "__main__":
    main()
