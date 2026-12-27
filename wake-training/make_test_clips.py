#!/usr/bin/env python3
"""Make the phrases evaluate.py plays. None of these voices is used in training.

  make_test_clips.py OUT --kokoro kokoro-v1.0.onnx --kokoro-voices voices-v1.0.bin --jarvis wake-word-benchmark/audio/jarvis

OUT/kokoro        "Hey Jarvis" from Kokoro's 54 voices             OUT/kokoro-near   phrases that only sound like it
OUT/real          a Kokoro "hey" in front of real people's "Jarvis" (Picovoice's recordings, Apache 2.0)
OUT/real-jarvis   the same recordings without the "hey"            OUT/breath        the phrase and a command in one breath
"""
import argparse
from pathlib import Path

import numpy as np

import phrases
from make_clips import trim
from sources import RATE, read_wav

TAKES = [("Hey Jarvis!", 1.0), ("Hey Jarvis.", 1.2), ("Hey Jarvis?", 0.9), ("Hey, Jarvis.", 1.0)]
COMMANDS = ["what time is it?", "set a timer for ten minutes.", "turn it down a little.", "what is the weather tomorrow?"]
HEY = "af_heart af_bella af_nova am_adam am_michael am_puck bf_emma bf_lily bm_george bm_lewis am_onyx af_sky".split()


def save(path: Path, x: np.ndarray, rate: int):
    from scipy.io import wavfile
    path.parent.mkdir(parents=True, exist_ok=True)
    wavfile.write(path, rate, (x / max(1e-6, np.abs(x).max()) * 0.6 * 32767).astype(np.int16))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("--kokoro", required=True)
    ap.add_argument("--kokoro-voices", required=True)
    ap.add_argument("--jarvis", required=True, type=Path)
    ap.add_argument("--voices", type=int, default=99, help="use only the first so many voices")
    a = ap.parse_args()
    from kokoro_onnx import Kokoro
    from scipy.signal import resample_poly
    tts, rng = Kokoro(a.kokoro, a.kokoro_voices), np.random.default_rng(1)
    near = [p for p in phrases.NEAR if "jarvis" not in p]
    for n, voice in enumerate(sorted(tts.get_voices())[:a.voices]):
        english = voice[0] in "ab"
        lang = "en-gb" if voice[0] == "b" else "en-us"
        for i, (text, speed) in enumerate(TAKES if english else TAKES[:2]):
            save(a.out / "kokoro" / f"{voice}_{i}.wav", *tts.create(text, voice=voice, speed=speed, lang=lang))
        for i, text in enumerate(rng.choice(near, 3, replace=False)):
            save(a.out / "kokoro-near" / f"{voice}_{i}.wav", *tts.create(f"{text}.", voice=voice, speed=1.0, lang="en-us"))
        if english:
            save(a.out / "breath" / f"{voice}.wav", *tts.create(f"Hey Jarvis {COMMANDS[n % 4]}", voice=voice, speed=1.1, lang="en-us"))
    heys = []
    for voice in HEY:
        x, rate = tts.create("Hey.", voice=voice, speed=1.1, lang="en-us")
        heys.append(trim(resample_poly(x, RATE, rate).astype(np.float32), RATE))
    for path in sorted(a.jarvis.glob("*.wav")):
        x = read_wav(path)
        word = trim(x, RATE)
        if not 0.4 * RATE < len(word) < 1.1 * RATE:                    # a click or a second voice in the recording
            continue
        hey = heys[int(rng.integers(len(heys)))]
        hey = hey * np.sqrt((word ** 2).mean() / (hey ** 2).mean())
        save(a.out / "real" / path.name, np.concatenate([hey, np.zeros(int(rng.uniform(0, 0.06) * RATE)), word]), RATE)
        save(a.out / "real-jarvis" / path.name, x[-int(2.5 * RATE):], RATE)
    for folder in sorted(a.out.iterdir()):
        print(folder.name, len(list(folder.glob("*.wav"))))


if __name__ == "__main__":
    main()
