#!/usr/bin/env python3
"""Compare wake word models on audio they were not trained on, through the same library the package's container uses (pyopen-wakeword).

  evaluate.py DATA --models FOLDER --model old.tflite --model new.tflite --wake NAME=FOLDER ... [--near NAME=FOLDER ...] [--together] [--json report.json]

With --together the last column is what happens when the models listen side by side: it fires when any of them does

FOLDER holds 16-bit WAV files, one phrase each. Every phrase is played clean and in simulated rooms with noise; ordinary speech, words, music and
speech over music ("television") count the false wakes per hour. The rooms, noise, notes and recordings are the "test" ones.
"""
import argparse
import json
import math
import multiprocessing as mp
import os
from pathlib import Path

import numpy as np

from features import HOP, RATE, WARM, WINDOWS, Embedder, Room
from sources import read_wav

LEVELS = (0.3, 0.5, 0.7, 0.9)
_models = _embed = _args = None


def _start(args):
    global _models, _embed, _args
    from pyopen_wakeword import OpenWakeWord
    _args, _embed = args, Embedder(args.models)
    _models = [OpenWakeWord.from_model(m) for m in args.model]


def scores(pcm: np.ndarray) -> np.ndarray:
    """[models, steps]: what the container would see, 80 ms at a time. It starts with silence, of which only the last 2 s can matter."""
    out = []
    looks = _embed(np.concatenate([np.zeros((WARM + WINDOWS) * HOP, np.int16), pcm]))
    for m in _models:
        m.reset()
        out.append([p for e in looks for p in m.process_streaming(e[None, None, None])])
    return np.array(out + [np.max(out, axis=0)] if _args.together else out)


def phrase_sound(data: Path, path, setting: str, k: int) -> np.ndarray:
    rng = np.random.default_rng(k)
    x = read_wav(path)
    dry = np.concatenate([np.zeros(int(rng.uniform(1.5, 1.6) * RATE), np.float32), x, np.zeros(int(1.0 * RATE), np.float32)])
    if setting == "clean":
        return (dry / (np.abs(dry).max() + 1e-9) * 12000).astype(np.int16)
    return Room(data / "audio", "test", rng)(dry, snr={"room": (10, 25), "noisy room": (0, 10)}[setting], hard=False)


def _phrase(job):
    kind, group, path, setting, k = job
    return kind, group, setting, scores(phrase_sound(_args.data, path, setting, k)).max(axis=1)


def ordinary_sound(data: Path, name: str, at: int, n: int, k: int) -> np.ndarray:
    folder, rng = data / "audio", np.random.default_rng(k)
    load = lambda f: np.load(folder / f"test-{f}.npy", mmap_mode="r")      # noqa: E731
    if name == "television":
        speech, song = load("speech"), load("music")
        s = np.asarray(speech[at:at + n], np.float32)
        start = int(rng.integers(0, len(song) - len(s)))
        return Room(folder, "test", rng)(s + np.asarray(song[start:start + len(s)], np.float32) * rng.uniform(0.02, 0.15), snr=(15, 40), hard=False)
    return np.asarray(load(name)[at:at + n])


def _ordinary(job):
    name, *where = job
    x = ordinary_sound(_args.data, name, *where)
    out, step = scores(x), int(2 * RATE / HOP)
    found = []
    for row in out:
        per = []
        for level in LEVELS:
            count, last = 0, -step
            for i in np.flatnonzero(row > level):
                if i - last >= step:
                    count, last = count + 1, i
            per.append(count)
        found.append(per)
    return name, len(x) / RATE / 3600, np.array(found)


def ordinary_jobs(data: Path, hours: float) -> list:
    """Everything ordinary_sound() can play, in pieces of three minutes."""
    jobs, block = [], 180 * RATE
    for name, source in (("speech", "speech"), ("television", "speech"), ("words", "words"), ("music", "music"), ("noise", "noise")):
        total = min(len(np.load(data / "audio" / f"test-{source}.npy", mmap_mode="r")), int(hours * 3600 * RATE))
        jobs += [(name, s, min(block, total - s), 800 + k) for k, s in enumerate(range(0, total - 5 * RATE, block))]
    return jobs


def upper(count: int, hours: float) -> float:
    """The false wakes per hour that 95 % confidence cannot rule out (Poisson)."""
    lo, hi = count, count + 10 + 4 * math.sqrt(count + 1)
    for _ in range(60):
        mid = (lo + hi) / 2
        below = sum(math.exp(-mid + k * math.log(mid) - math.lgamma(k + 1)) for k in range(count + 1)) if mid else 1
        lo, hi = (mid, hi) if below > 0.05 else (lo, mid)
    return hi / hours


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data", type=Path)
    ap.add_argument("--models", required=True, type=Path, help="folder with melspectrogram.onnx and embedding_model.onnx")
    ap.add_argument("--model", action="append", required=True)
    ap.add_argument("--wake", action="append", default=[])
    ap.add_argument("--near", action="append", default=[])
    ap.add_argument("--together", action="store_true")
    ap.add_argument("--hours", type=float, default=99)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args()
    phrases = []
    for kind, groups in (("wake", a.wake), ("near", a.near)):
        for group in groups:
            name, folder = group.split("=", 1)
            files = sorted(Path(folder).glob("*.wav"))
            if not files:
                raise SystemExit(f"no WAV files in {folder}")
            phrases += [(kind, name, p, s, 7000 + i) for i, p in enumerate(files) for s in ("clean", "room", "noisy room")]
    sound = ordinary_jobs(a.data, a.hours)
    names = a.model + ["together"] * a.together
    report = {"models": names, "levels": LEVELS, "phrases": [], "ordinary": []}
    with mp.get_context("spawn").Pool(a.jobs, _start, (a,)) as pool:
        got = {}
        for kind, group, setting, top in pool.imap_unordered(_phrase, phrases, chunksize=8):
            got.setdefault((kind, group, setting), []).append(top)
        ordinary = {}
        for name, hours, found in pool.imap_unordered(_ordinary, sound):
            h, f = ordinary.get(name, (0, 0))
            ordinary[name] = (h + hours, f + found)
    print(f"fires at {'  '.join(map(str, LEVELS))}, in the order of the models: {names}")
    for (kind, group, setting), rows in sorted(got.items(), reverse=True):
        rows = np.array(rows)
        rates = [[float((rows[:, m] > level).mean()) for level in LEVELS] for m in range(rows.shape[1])]
        report["phrases"].append({"kind": kind, "group": group, "setting": setting, "clips": len(rows), "fires": rates})
        print(f"{kind} {group}, {setting} ({len(rows)}): " + " | ".join(" ".join(f"{100 * r:5.1f}%" for r in per) for per in rates))
    for name, (hours, found) in ordinary.items():
        report["ordinary"].append({"sound": name, "hours": hours, "false_wakes": found.tolist(), "per_hour_95": [upper(int(f[1]), hours) for f in found]})
        print(f"false wakes, {name} ({hours:.1f} h): " + " | ".join(" ".join(f"{c:4d}" for c in per) + f"  (at 0.5: below {upper(int(per[1]), hours):.2f} an hour)" for per in found))
    if a.json:
        a.json.write_text(json.dumps(report, indent=1) + "\n")


if __name__ == "__main__":
    main()
