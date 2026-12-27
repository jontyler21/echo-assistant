#!/usr/bin/env python3
"""Download the training audio of sources.json, check it, and turn it into long 16 kHz recordings: DATA/audio/{train,test}-{speech,noise,music}.npy

  sources.py DATA            about 11 GB to download and 30 GB of disk while it runs

Room echoes and steady noise are computed here, so no recording is needed for them. Needs numpy, scipy and pyroomacoustics.
"""
import argparse
import csv
import hashlib
import json
import tarfile
import urllib.request
import zlib
from pathlib import Path

import numpy as np

RATE = 16000
ALLOWED = {"CC BY 4.0", "CC0", "Apache 2.0", "MIT", "Public domain"}      # none of these limits commercial use
HERE = Path(__file__).resolve().parent


def load_sources(path=HERE / "sources.json") -> list:
    found = json.loads(Path(path).read_text())["sources"]
    for s in found:
        if s["licence"] not in ALLOWED:
            raise SystemExit(f"{s['name']}: the licence {s['licence']!r} is not one of {sorted(ALLOWED)}")
    return found


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def fetch(src: dict, folder: Path) -> Path:
    """Download and unpack one source; a finished one is kept."""
    out = folder / src["name"]
    if (out / ".complete").exists():
        return out
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / (src["name"] + ".tar.gz")
    if not archive.exists():
        print(f"downloading {src['name']}", flush=True)
        part = archive.with_suffix(".part")
        with urllib.request.urlopen(src["url"], timeout=60) as r, open(part, "wb") as f:
            while block := r.read(1 << 20):
                f.write(block)
        part.rename(archive)
    if sha256(archive) != src["sha256"]:
        raise SystemExit(f"{archive} is not the expected file (checksum). Delete it and try again.")
    out.mkdir(exist_ok=True)
    with tarfile.open(archive) as t:
        t.extractall(out, filter="data")
    (out / ".complete").touch()
    archive.unlink()
    return out


def read_wav(path) -> np.ndarray:
    from scipy.io import wavfile
    from scipy.signal import resample_poly
    rate, x = wavfile.read(path)
    if x.ndim > 1:
        x = x[:, 0]
    x = x / 32768.0 if x.dtype == np.int16 else x / 2147483648.0 if x.dtype == np.int32 else x
    if rate != RATE:
        g = np.gcd(rate, RATE)
        x = resample_poly(x, RATE // g, rate // g)
    return x.astype(np.float32)


def join(paths, limit_s: float) -> np.ndarray:
    """One recording after another, each at the same loudness, as int16."""
    parts, total = [], 0
    for p in paths:
        x = read_wav(p)
        level = np.sqrt(np.mean(x * x)) if len(x) else 0
        if level < 1e-4:
            continue
        parts.append((np.clip(x * min(0.08 / level, 0.95 / np.abs(x).max()), -1, 1) * 32767).astype(np.int16))
        total += len(x)
        if total > limit_s * RATE:
            break
    return np.concatenate(parts)


def fleurs(root: Path, lang: str) -> dict:
    """{'train': [...], 'test': [...]}: for English, whole sentences are kept apart, and all of dev and test is test."""
    out = {"train": [], "test": []}
    for split in ("train", "dev", "test"):
        with open(root / lang / f"{split}.tsv", encoding="utf-8") as f:
            for row in csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
                held = lang == "en_us" and (split != "train" or zlib.crc32(row[0].encode()) % 2)
                path = root / lang / "audio" / split / row[1]
                if path.exists():
                    out["test" if held else "train"].append(path)
    return out


def music(folder: Path, seconds: int, seed: int) -> np.ndarray:
    """Simple tunes with chords and a beat, made of NSynth notes."""
    rng = np.random.default_rng(seed)
    notes = {}
    for p in sorted(folder.rglob("*.wav")):
        kind, pitch = p.name.split("_")[0], int(p.stem.split("-")[1])
        if 36 <= pitch <= 84:
            notes.setdefault(kind, {}).setdefault(pitch, []).append(p)
    kinds, out = sorted(notes), np.zeros((seconds + 5) * RATE, np.float32)
    cache, at = {}, 0.0
    while at < seconds:
        key, beat = int(rng.integers(0, 12)), rng.uniform(0.3, 0.7)
        band = [k for k in rng.choice(kinds, 3, replace=False)]
        for bar in range(8):
            root = key + int(rng.choice([0, 5, 7, 9]))
            for step in range(4):
                chord = [(band[0], 48 + root % 12), (band[1], 60 + (root + int(rng.choice([0, 4, 7]))) % 12), (band[2], 60 + (root + int(rng.choice([2, 4, 7, 9]))) % 12)]
                for kind, pitch in chord if step == 0 else chord[1:]:
                    options = notes[kind].get(pitch)
                    start = int((at + (bar * 4 + step) * beat) * RATE)
                    if not options or start >= seconds * RATE:
                        continue
                    path = options[int(rng.integers(len(options)))]
                    if path not in cache:
                        if len(cache) > 1500:
                            cache.clear()
                        cache[path] = read_wav(path)
                    x = cache[path][:int(RATE * beat * 3)]
                    out[start:start + len(x)] += x * rng.uniform(0.3, 1.0)
        at += 32 * beat
    out = out[:seconds * RATE]
    return (np.tanh(out / (3 * out.std())) * 20000).astype(np.int16)


def steady(seconds: int, seed: int) -> np.ndarray:
    """Fans, hum and hiss: noise with a random slope and mains hum, changing every 10 seconds."""
    rng, parts = np.random.default_rng(seed), []
    for _ in range(seconds // 10):
        n = 10 * RATE
        f = np.fft.rfftfreq(n, 1 / RATE)
        shape = 1 / np.maximum(f, 40) ** rng.uniform(0, 1.2) * (1 + rng.uniform(0, 6) * np.exp(-((f - rng.uniform(80, 3000)) / rng.uniform(30, 500)) ** 2))
        x = np.fft.irfft(np.fft.rfft(rng.normal(size=n)) * shape)
        x /= x.std()
        if rng.random() < 0.4:
            t = np.arange(n) / RATE
            x += sum(rng.uniform(0, 1.0) / k * np.sin(2 * np.pi * k * rng.choice([50, 60]) * t) for k in range(1, 6))
        parts.append((np.clip(x / np.abs(x).max(), -1, 1) * 20000).astype(np.int16))
    return np.concatenate(parts)


def rooms(count: int, seed: int) -> np.ndarray:
    """Echoes of random living rooms, bedrooms and kitchens, speaker 0.4 to 5 m from the microphone. [count, 0.5 s]"""
    import pyroomacoustics as pra
    rng, out = np.random.default_rng(seed), np.zeros((count, RATE // 2), np.float32)
    for k in range(count):
        size = np.array([rng.uniform(2.5, 7), rng.uniform(2.5, 6), rng.uniform(2.3, 3.2)])
        absorb, order = pra.inverse_sabine(max(rng.uniform(0.15, 0.6), 0.17 * size.prod() / (2 * (size[0] * size[1] + size[0] * size[2] + size[1] * size[2]))), size)
        room = pra.ShoeBox(size, fs=RATE, materials=pra.Material(min(absorb, 0.95)), max_order=min(order, 14))
        mic = np.array([rng.uniform(0.2, size[0] - 0.2), rng.uniform(0.1, 0.6), rng.uniform(0.6, 1.4)])      # on a shelf, near a wall
        for _ in range(100):
            talker = np.array([rng.uniform(0.3, size[0] - 0.3), rng.uniform(0.3, size[1] - 0.3), rng.uniform(1.0, 1.8)])
            if 0.4 <= np.linalg.norm(talker - mic) <= 5:
                break
        room.add_source(talker)
        room.add_microphone(mic)
        room.compute_rir()
        h = np.asarray(room.rir[0][0], np.float32)
        h = h[max(0, int(np.abs(h).argmax()) - 8):][:out.shape[1]]                    # the direct sound first, so the end of the phrase stays put
        out[k, :len(h)] = h / np.sqrt((h * h).sum())
    return out


def prepare(data: Path):
    where = {s["name"]: (s, fetch(s, data / "raw")) for s in load_sources()}
    audio, rng = data / "audio", np.random.default_rng(7)
    audio.mkdir(exist_ok=True)

    def save(name, make):
        if not (audio / f"{name}.npy").exists():
            x = make()
            np.save(audio / f"{name}.npy", x)
            print(f"{name}: {x.size / RATE / 3600:.1f} h", flush=True)

    speech = {"train": [], "test": []}
    for s, root in where.values():
        if s["kind"] == "fleurs":
            for split, paths in fleurs(root, s["lang"]).items():
                speech[split] += paths
    words = where["speech-commands"][1]
    held = {line.strip() for f in ("testing_list.txt", "validation_list.txt") for line in (words / f).read_text().splitlines()}
    clips = sorted(p for p in words.glob("*/*.wav") if not p.parent.name.startswith("_"))
    split = {"test": [p for p in clips if str(p.relative_to(words)) in held], "train": [p for p in clips if str(p.relative_to(words)) not in held]}
    for part in ("train", "test"):
        rng.shuffle(speech[part])
        rng.shuffle(split[part])
        save(f"{part}-speech", lambda: join(speech[part], 1e9))
        save(f"{part}-words", lambda: join(split[part], 6 * 3600 if part == "train" else 2 * 3600))
    noise = sorted((words / "_background_noise_").glob("*.wav"))
    for_test = [p for p in noise if p.stem in ("doing_the_dishes", "running_tap")]
    save("train-noise", lambda: np.concatenate([join([p for p in noise if p not in for_test], 1e9), steady(900, 1)]))
    save("test-noise", lambda: np.concatenate([join(for_test, 1e9), steady(120, 2)]))
    save("train-music", lambda: music(where["nsynth-valid"][1], 1800, 3))
    save("test-music", lambda: music(where["nsynth-test"][1], 900, 4))
    save("train-rooms", lambda: rooms(400, 5))
    save("test-rooms", lambda: rooms(80, 6))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data", type=Path)
    prepare(ap.parse_args().data)
