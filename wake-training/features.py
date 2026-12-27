"""Make the clips sound like a room, and turn audio into what the wake word model sees: one 96-number speech embedding every 80 ms.

The numbers are the same as those of the package's wake word container (test_wake_training.py compares them): each 80 ms step takes 1760 samples
to 8 mel frames, and each embedding covers 76 of them.
"""
import os
from pathlib import Path

import numpy as np

RATE, HOP, MEL_IN = 16000, 1280, 1760
WARM = 10                      # steps of audio before the first embedding
WINDOWS = 16                   # embeddings the model sees at once: about 2 s
FIRING = 4                     # the steps after the end of the phrase in which the model should fire: 0.32 s


def embedding_end(i):
    """The sample at which the audio behind embedding i of a clip stops."""
    return (np.asarray(i) + WARM) * HOP - 160


class Embedder:
    def __init__(self, folder):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = opts.inter_op_num_threads = 1
        self.mel, self.emb = (ort.InferenceSession(os.fspath(Path(folder) / f), opts, providers=["CPUExecutionProvider"])
                              for f in ("melspectrogram.onnx", "embedding_model.onnx"))

    def __call__(self, pcm: np.ndarray) -> np.ndarray:
        """int16 audio -> [embeddings, 96]. No silence is put in front, unlike in the container."""
        x = np.asarray(pcm).astype(np.float32)
        steps = (len(x) - (MEL_IN - HOP)) // HOP
        if steps < WARM:
            return np.zeros((0, 96), np.float32)
        chunks = np.lib.stride_tricks.sliding_window_view(x, MEL_IN)[:steps * HOP:HOP]
        # one step at a time: the mel model cuts everything 80 dB below the loudest sound of its input, so a batch would change quiet steps
        mels = np.concatenate([self.mel.run(None, {"input": np.ascontiguousarray(c[None])})[0].reshape(8, 32) for c in chunks]) / 10 + 2
        looks = np.lib.stride_tricks.sliding_window_view(mels, 76, axis=0)[0:(steps - WARM) * 8 + 1:8].transpose(0, 2, 1)
        out = [self.emb.run(None, {"input_1": np.ascontiguousarray(looks[i:i + 64])[..., None]})[0].reshape(-1, 96) for i in range(0, len(looks), 64)]
        return np.concatenate(out)


class Room:
    """Random rooms, noise, loudness and microphone colour. `part` is "train" or "test": the two share no recording and no room."""

    def __init__(self, audio, part: str, rng):
        load = lambda name: np.load(Path(audio) / f"{part}-{name}.npy", mmap_mode="r")      # noqa: E731
        self.rng, self.echoes = rng, load("rooms")
        self.beds = [load("noise"), load("noise"), load("music"), load("speech")]

    def cut(self, bed, n: int) -> np.ndarray:
        at = int(self.rng.integers(0, len(bed) - n))
        return np.asarray(bed[at:at + n], np.float32)

    def colour(self, x: np.ndarray) -> np.ndarray:
        """A cheap microphone behind plastic: a gentle random tilt with a few bumps, and nothing below 60 to 250 Hz."""
        n = len(x)
        f = np.fft.rfftfreq(n, 1 / RATE)
        points = np.log(np.array([50, 200, 500, 1200, 2500, 4500, 8000.0]))
        gain = np.interp(np.log(np.maximum(f, 1)), points, self.rng.normal(0, 4, len(points)))
        low = self.rng.uniform(60, 250)
        return np.fft.irfft(np.fft.rfft(x) * 10 ** (gain / 20) / np.sqrt(1 + (low / np.maximum(f, 1)) ** 4), n)

    def __call__(self, dry: np.ndarray, snr=(-2, 30), hard: bool = True) -> np.ndarray:
        """float audio -> int16, as this room's microphone would record it."""
        from scipy.signal import fftconvolve
        rng, n = self.rng, len(dry)
        x = fftconvolve(dry, self.echoes[int(rng.integers(len(self.echoes)))])[:n] if rng.random() < 0.8 else dry.copy()
        loud = np.abs(x) > 0.05 * (np.abs(x).max() + 1e-9)
        level = np.sqrt(np.mean(x[loud] ** 2)) if loud.any() else 1.0
        if rng.random() < 0.85:
            bed = self.cut(self.beds[int(rng.integers(len(self.beds)))], n)
            bed = fftconvolve(bed, self.echoes[int(rng.integers(len(self.echoes)))])[:n] if rng.random() < 0.5 else bed
            x = x + bed * (level / (np.sqrt(np.mean(bed ** 2)) + 1e-6)) * 10 ** (-rng.uniform(*snr) / 20)
        x = self.colour(x + rng.normal(0, level * 10 ** (-rng.uniform(30, 55) / 20), n))
        peak = 10 ** (rng.uniform(-38, 0) / 20) * 32767
        x = x / (np.abs(x).max() + 1e-9) * peak
        if hard and rng.random() < 0.05:
            x = x * rng.uniform(1.5, 4)                      # too loud: it clips
        return np.clip(np.round(x), -32768, 32767).astype(np.int16)


def bend(x: np.ndarray, rng) -> np.ndarray:
    """A little faster and higher, or slower and deeper: more kinds of voices than the 904, children's among them."""
    factor = rng.uniform(0.86, 1.2)
    n = int(len(x) / factor)
    return np.interp(np.arange(n) * factor, np.arange(len(x)), x)


def place(phrase: np.ndarray, before, after, steps: int, end: int) -> np.ndarray:
    """A clip of `steps` steps with the phrase ending at sample `end`, `before` ending where it starts and `after` following it."""
    n = steps * HOP + MEL_IN - HOP
    out = np.zeros(n, np.float32)
    start = end - len(phrase)
    out[max(0, start):end] = phrase[max(0, -start):]
    if before is not None and start > 0:
        k = min(start, len(before))
        out[start - k:start] += before[-k:]
    if after is not None and end < n:
        k = min(n - end, len(after))
        out[end:end + k] += after[:k]
    return out
