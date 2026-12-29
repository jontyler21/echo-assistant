#!/usr/bin/env python3
"""Turn the clips (make_clips.py) and recordings (sources.py) into training data: ordinary sound in DATA/features/*.npy, which
every phrase shares, and the voices in DATA/features/PHRASE/*.npz

  make_features.py DATA --phrase hey_jarvis --clips clips/hey_jarvis --models FOLDER [--rounds 3] [--jobs 4]

FOLDER holds openWakeWord's melspectrogram.onnx and embedding_model.onnx (README.md says where they come from).
Every tenth voice, and a slice of the ordinary speech, is kept aside to choose the best training step.
"""
import argparse
import multiprocessing as mp
import os
from pathlib import Path

import numpy as np

import phrases
from features import FIRING, HOP, MEL_IN, RATE, WARM, WINDOWS, Embedder, Room, bend, embedding_end, place

STEPS = WARM - 1 + WINDOWS + 12        # 13 windows a clip
_embed = _args = None


def held_out(sid: int) -> bool:
    return sid % 10 == 0


def _start(args):
    global _embed, _args
    _embed, _args = Embedder(args.models), args


def windows(emb: np.ndarray, picks) -> np.ndarray:
    return np.stack([emb[i:i + WINDOWS] for i in picks]).astype(np.float16)


def _voice(sid: int):
    """The windows of one voice: phrase just finished (wake), and everything it must not fire on (near)."""
    path = Path(_args.data) / "features" / _args.phrase / f"voice-{sid:04d}.npz"
    source = Path(_args.clips) / f"{sid:04d}.npz"
    if path.exists() or not source.exists():
        return 0
    with np.load(source) as z:
        clips = {k: z[k].astype(np.float32) for k in z.files}
    speech = [v for k, v in clips.items() if k.startswith("speech")]
    rng = np.random.default_rng(50000 + sid)
    room = Room(Path(_args.data) / "audio", "train", rng)
    wake, near = [], []
    ends = embedding_end(np.arange(STEPS - WARM + 1))[WINDOWS - 1:]                    # where the audio of each window stops
    for _ in range(_args.rounds):
        for key, clip in clips.items():
            kind = key.split("|")[0]
            phrase = bend(clip, rng)
            end = STEPS * HOP - int(rng.uniform(0.40, 0.55) * RATE)
            before = bend(speech[rng.integers(len(speech))], rng) if speech and rng.random() < 0.2 else None
            if before is not None:
                before = np.concatenate([before, np.zeros(int(rng.uniform(0.05, 0.6) * RATE), np.float32)])
            after = None
            if speech and rng.random() < 0.4:                                          # the command in the same breath
                after = np.concatenate([np.zeros(int(rng.uniform(0, 0.25) * RATE), np.float32), bend(speech[rng.integers(len(speech))], rng)])
            emb = _embed(room(place(phrase, before, after, STEPS, end)))
            late = (ends - end) / RATE
            if kind == "wake":
                wake.append(windows(emb, np.flatnonzero(late >= 0)[:FIRING]))
                early = np.flatnonzero(late < -0.40 * len(phrase) / RATE)               # "hey jar": not yet
                if len(early):
                    near.append(windows(emb, early[-1:]))
            else:
                near.append(windows(emb, np.sort(rng.choice(len(ends), 4, replace=False))))
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, wake=np.concatenate(wake) if wake else np.zeros((0, WINDOWS, 96), np.float16), near=np.concatenate(near))
    os.replace(tmp, path)
    return 1


def _stream(job):
    """Four minutes of ordinary sound, in a new room every 5 to 20 seconds, as one run of embeddings."""
    name, at, n, k = job
    path = Path(_args.data) / "features" / f"stream-{name}-{k:04d}.npy"
    if path.exists():
        return 0
    rng = np.random.default_rng(90000 + k * 17 + len(name) * 100003)
    x = np.load(Path(_args.data) / "audio" / f"train-{name}.npy", mmap_mode="r")[at:at + n].astype(np.float32)
    room, parts, i = Room(Path(_args.data) / "audio", "train", rng), [], 0
    while i < len(x):
        m = int(rng.uniform(5, 20) * RATE)
        if len(piece := x[i:i + m]) > RATE:
            parts.append(room(piece, snr=(0, 40)) if rng.random() < 0.8 else np.clip(piece * rng.uniform(0.05, 1), -32768, 32767).astype(np.int16))
        i += m
    np.save(path, _embed(np.concatenate(parts)).astype(np.float16))
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data", type=Path)
    ap.add_argument("--phrase", required=True, choices=phrases.PHRASES)
    ap.add_argument("--clips", required=True, type=Path)
    ap.add_argument("--models", required=True, type=Path)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--hours", type=float, default=30, help="hours of ordinary speech to use")
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args()
    (a.data / "features" / a.phrase).mkdir(parents=True, exist_ok=True)
    jobs, block = [], 240 * RATE
    for name, hours in (("speech", a.hours), ("words", 6), ("noise", 1), ("music", 0.5)):
        total = min(len(np.load(a.data / "audio" / f"train-{name}.npy", mmap_mode="r")), int(hours * 3600 * RATE))
        jobs += [(name, s, block, k) for k, s in enumerate(range(0, total - MEL_IN * 20, block))]
    with mp.get_context("spawn").Pool(a.jobs, _start, (a,)) as pool:
        for what, work, items in (("streams", _stream, jobs), ("voices", _voice, [int(p.stem) for p in sorted(a.clips.glob("[0-9]*.npz")) if p.stem.isdigit()])):
            for n, _ in enumerate(pool.imap_unordered(work, items), 1):
                if n % 100 == 0 or n == len(items):
                    print(f"{what}: {n}/{len(items)}", flush=True)


if __name__ == "__main__":
    main()
