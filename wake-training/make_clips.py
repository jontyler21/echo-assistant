#!/usr/bin/env python3
"""Speak the phrases of phrases.py with the 904 voices of Piper's "libritts high" model and save them as 16 kHz clips, one file per voice.

Only that model is used, because it was trained from scratch on LibriTTS (CC BY 4.0). Most other Piper voices, "libritts_r medium" of the usual
wake word recipes included, were fine-tuned from voices whose recordings may not be used commercially (see README.md).

  make_clips.py --voice en-us-libritts-high.onnx --phrase hey_jarvis --out clips/hey_jarvis [--jobs 4] [--speakers 904]
                [--reuse clips/other_phrase ...]    take recordings of the same words by the same voice from there: making them is slow
"""
import argparse
import json
import math
import multiprocessing as mp
import os
from pathlib import Path

import numpy as np

import phrases

RATE = 16000
SPEECH_TAKES = 3
_session = _config = _phonemizer = _phrase = None


def trim(x: np.ndarray, rate: int) -> np.ndarray:
    """Cut the silence at both ends. The end matters: training puts its label where the phrase stops."""
    n = max(1, rate // 50)
    level = np.sqrt(np.convolve(x * x, np.ones(n) / n, "same"))
    loud = np.flatnonzero(level > 0.04 * level.max()) if level.size and level.max() > 0 else []
    return x[loud[0]:loud[-1] + 1] if len(loud) else x[:0]


def pick(rng, pairs):
    weights = np.array([w for _, w in pairs], float)
    return pairs[rng.choice(len(pairs), p=weights / weights.sum())][0]


def to_ids(ipa: str, table: dict) -> list:
    out = list(table["^"]) + list(table["_"])
    for ch in ipa:
        if ch in table:
            out += list(table[ch]) + list(table["_"])
    return out + list(table["$"])


def _start(voice: str, phrase: str):
    global _session, _config, _phonemizer, _phrase
    import onnxruntime as ort
    from piper_tts.phonemize_espeak import EspeakPhonemizer
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    _session = ort.InferenceSession(voice, opts, providers=["CPUExecutionProvider"])
    _config = json.loads(Path(voice + ".json").read_text())
    _phonemizer = EspeakPhonemizer()
    _phrase = phrases.PHRASES[phrase]


def _ipa(text: str) -> str:
    return "".join("".join(sentence) for sentence in _phonemizer.phonemize("en-us", text))


def _speak(job):
    from scipy.signal import resample_poly
    sid, out, reuse = job
    path = Path(out) / f"{sid:04d}.npz"
    if path.exists():
        return 0
    rng = np.random.default_rng(1000 + sid)
    made = {}                                          # (kind, words) -> recordings that another phrase already has
    for folder in reuse:
        if (old := Path(folder) / f"{sid:04d}.npz").exists():
            with np.load(old) as z:
                for k in z.files:
                    kind, _, text = k.split("|", 2)
                    made.setdefault((kind, text.lower()), []).append(z[k])
    items = []
    for _ in range(_phrase.takes[0]):
        opening = pick(rng, _phrase.openings) if _phrase.openings else ""
        ipa = pick(rng, _phrase.ipa)
        ipa = _ipa(opening) + pick(rng, phrases.WAKE_JOIN) + ipa if opening else ipa.replace(" ", pick(rng, phrases.WAKE_JOIN), 1)
        items.append(("wake", f"{opening} {_phrase.text}".strip(), ipa + pick(rng, phrases.WAKE_END)))
    near = [str(t) for t in rng.permutation(sorted(set(_phrase.near)))]
    near = sorted(near, key=lambda t: ("near", t) not in made)[:_phrase.takes[1]]
    if _phrase.openings:
        near = [f"{pick(rng, _phrase.openings)} {t}".strip() if n % 2 else t for n, t in enumerate(near)]
    speech = sorted(map(str, rng.permutation(phrases.SPEECH)), key=lambda t: ("speech", t.lower()) not in made)[:SPEECH_TAKES]
    items += [("near", t, _ipa(t) + ".") for t in near] + [("speech", t, _ipa(t) + ".") for t in speech]
    clips, new = {}, []
    for kind, text, ipa in items:
        if old := made.get((kind, text.lower())):
            clips[f"{kind}|old{len(clips)}|{text}"] = old.pop()
        else:
            new.append((kind, text, ipa))
    items = new
    rate, table = _config["audio"]["sample_rate"], _config["phoneme_id_map"]
    g = math.gcd(RATE, rate)
    for start in range(0, len(items), 5):              # small batches of one voice; each batch has its own speed and liveliness
        batch = items[start:start + 5]
        ids = [to_ids(ipa, table) for _, _, ipa in batch]
        grid = np.zeros((len(ids), max(map(len, ids))), np.int64)
        for row, seq in zip(grid, ids):
            row[:len(seq)] = seq
        scales = np.array([rng.uniform(0.4, 0.8), rng.uniform(0.75, 1.35), rng.uniform(0.4, 1.0)], np.float32)
        audio = _session.run(None, {"input": grid, "input_lengths": np.array([len(s) for s in ids], np.int64), "scales": scales,
                                    "sid": np.array([sid], np.int64)})[0]
        for k, (kind, text, _) in enumerate(batch):
            x = trim(audio[k].ravel().astype(np.float32), rate)
            x = resample_poly(x, RATE // g, rate // g)
            if kind == "wake" and not _phrase.seconds[0] * RATE <= len(x) <= _phrase.seconds[1] * RATE:       # the voice stumbled
                continue
            if len(x) < 0.1 * RATE:
                continue
            clips[f"{kind}|{start + k}|{text}"] = np.clip(x / max(1e-6, np.abs(x).max()) * 29000, -32768, 32767).astype(np.int16)
    tmp = path.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, **clips)
    os.replace(tmp, path)
    return len(clips)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--phrase", required=True, choices=phrases.PHRASES)
    ap.add_argument("--out", required=True)
    ap.add_argument("--reuse", action="append", default=[])
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    ap.add_argument("--speakers", type=int, default=904)
    a = ap.parse_args()
    Path(a.out).mkdir(parents=True, exist_ok=True)
    total = 0
    with mp.get_context("spawn").Pool(a.jobs, _start, (a.voice, a.phrase)) as pool:
        for n, made in enumerate(pool.imap_unordered(_speak, [(s, a.out, a.reuse) for s in range(a.speakers)]), 1):
            total += made
            if n % 50 == 0 or n == a.speakers:
                print(f"{n}/{a.speakers} voices, {total} new clips", flush=True)


if __name__ == "__main__":
    main()
