#!/usr/bin/env python3
"""Compare wake words as the assistant uses them: the model hears something, then the assistant writes down the last 1.6 s with its speech
recognition (Parakeet) and goes on only if that looks like the wake word. evaluate.py tests the models alone.

  evaluate_whole.py DATA --models FOLDER --speech-model PARAKEET --system jarvis=hey_jarvis:own/hey_jarvis.tflite
                    --system both=okay_nocti:own/okay_nocti.tflite,nocti:own/nocti.tflite --wake jarvis:NAME=FOLDER --wake both:NAME=FOLDER ...
                    [--near SYSTEM:NAME=FOLDER ...] [--hours 99] [--json report.json]

A system is one wake word setting: the names the listener asks for, each with its model. --wake and --near give the phrases a system must and must
not react to; the ordinary sound is the same for all. Sounds, rooms and noise are those of evaluate.py.
"""
import argparse
import json
import multiprocessing as mp
import os
import sys
from pathlib import Path

import numpy as np

import evaluate
from features import HOP, RATE

LISTENER = Path(__file__).resolve().parents[1] / "echo-listener"
LEVEL, REST, HEARD = 0.5, int(2 * RATE / HOP), int(1.6 * RATE)        # the container's threshold and pause, and what the listener checks (echo_wakegate.RING_S)
_args = _speech = _gate = _names = None


def system(text: str):
    name, models = text.split("=", 1)
    return name, [tuple(m.split(":", 1)) for m in models.split(",")]


def _start(args):
    global _args, _speech, _gate, _names
    import sherpa_onnx
    sys.path.insert(0, str(LISTENER))
    import echo_wakegate
    import echo_wakename
    _args, _gate, _names = args, echo_wakegate, echo_wakename
    _speech = sherpa_onnx.OfflineRecognizer.from_transducer(*(str(args.speech_model / f"{part}.int8.onnx") for part in ("encoder", "decoder", "joiner")),
                                                            tokens=str(args.speech_model / "tokens.txt"), model_type="nemo_transducer", num_threads=1)
    evaluate._start(args)


def written(sound: np.ndarray) -> str:
    stream = _speech.create_stream()
    stream.accept_waveform(RATE, sound.astype(np.float32) / 32768)
    _speech.decode_stream(stream)
    return stream.result.text


def passes(text: str, names: tuple) -> bool:
    """What echo_wakegate.matches() says with these names in the settings."""
    if names == _names.JARVIS:
        return _gate.matches(text)
    return "Jarvis" in (_names.WakeName(names).at_wake(text) or "")


def wakes(row: np.ndarray) -> list:
    found = []
    for i in np.flatnonzero(row > LEVEL):
        if not found or i - found[-1] >= REST:
            found.append(int(i))
    return found


def react(pcm: np.ndarray, systems: list, only_first: bool) -> list:
    """[(system, wakes, wakes that pass the check)]. Score t of evaluate.scores() is there once sample (t - 1) * HOP of pcm has been heard."""
    rows, out = evaluate.scores(pcm), []
    for name in systems:
        models = _args.system[name]
        found = wakes(np.max([rows[_args.model.index(path)] for _, path in models], axis=0))
        found = found[:1] if only_first else found
        names = tuple(n for n, _ in models)
        ends = [max(HOP, (t - 1) * HOP) for t in found]
        out.append((name, len(found), sum(passes(written(pcm[max(0, end - HEARD):end]), names) for end in ends)))
    return out


def _phrase(job):
    kind, name, group, path, setting, k = job
    return kind, group, setting, react(evaluate.phrase_sound(_args.data, path, setting, k), [name], True)


def _ordinary(job):
    pcm = evaluate.ordinary_sound(_args.data, *job)
    return job[0], len(pcm) / RATE / 3600, react(pcm, list(_args.system), False)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data", type=Path)
    ap.add_argument("--models", required=True, type=Path, help="folder with melspectrogram.onnx and embedding_model.onnx")
    ap.add_argument("--speech-model", required=True, type=Path, help="folder of sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8, as setup downloads it")
    ap.add_argument("--system", action="append", required=True, type=system)
    ap.add_argument("--wake", action="append", default=[])
    ap.add_argument("--near", action="append", default=[])
    ap.add_argument("--hours", type=float, default=99)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args()
    a.system, a.together = dict(a.system), False
    a.model = sorted({path for models in a.system.values() for _, path in models})
    phrases = []
    for kind, groups in (("wake", a.wake), ("near", a.near)):
        for group in groups:
            name, rest = group.split(":", 1)
            label, folder = rest.split("=", 1)
            files = sorted(Path(folder).glob("*.wav"))
            if name not in a.system or not files:
                ap.error(f"{group}: no such system, or no WAV files")
            phrases += [(kind, name, label, p, s, 7000 + i) for i, p in enumerate(files) for s in ("clean", "room", "noisy room")]
    got, ordinary = {}, {}
    with mp.get_context("spawn").Pool(a.jobs, _start, (a,)) as pool:
        for kind, group, setting, rows in pool.imap_unordered(_phrase, phrases, chunksize=8):
            for name, *counts in rows:
                got.setdefault((kind, name, group, setting), []).append(counts)
        for sound, hours, rows in pool.imap_unordered(_ordinary, evaluate.ordinary_jobs(a.data, a.hours)):
            for name, *counts in rows:
                h, c = ordinary.get((sound, name), (0, 0))
                ordinary[sound, name] = (h + hours, c + np.array(counts))
    report = {"systems": {n: [m for m, _ in models] for n, models in a.system.items()}, "phrases": [], "ordinary": []}
    for (kind, name, group, setting), rows in sorted(got.items(), reverse=True):
        heard, passed = (float(x) for x in np.mean(rows, axis=0))
        report["phrases"].append({"kind": kind, "system": name, "group": group, "setting": setting, "clips": len(rows), "model": heard, "checked": passed})
        print(f"{kind} {name}: {group}, {setting} ({len(rows)}): {heard:.1%}, after the check {passed:.1%}")
    for (sound, name), (hours, counts) in sorted(ordinary.items()):
        heard, passed = map(int, counts)
        report["ordinary"].append({"sound": sound, "system": name, "hours": hours, "model": heard, "checked": passed, "checked_per_hour_95": evaluate.upper(passed, hours)})
        print(f"false wakes {name}: {sound} ({hours:.1f} h): {heard}, after the check {passed}")
    if a.json:
        a.json.write_text(json.dumps(report, indent=1) + "\n")


if __name__ == "__main__":
    main()
