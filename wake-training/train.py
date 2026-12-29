#!/usr/bin/env python3
"""Train the wake word model on DATA/features and write it as a TFLite file the wake word container can load.

  train.py DATA --phrase hey_jarvis --out hey_jarvis.tflite [--steps 10000] [--per-hour 0.5] [--seed 0]

As it learns, the ordinary sound that fools the model most is shown to it more often. The version kept is the one that misses the fewest phrases of
held-out voices at --per-hour false wakes in held-out sound; its level becomes 0.5, the threshold the container uses.
"""
import argparse
import json
import os
import tempfile
import zlib
from pathlib import Path

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
import numpy as np   # noqa: E402

from features import FIRING, HOP, RATE, WINDOWS   # noqa: E402
from phrases import PHRASES   # noqa: E402

REST = int(2 * RATE / HOP)              # the container stays quiet for 2 s after a wake


def false_wakes(scores: np.ndarray, level: float) -> int:
    n, last = 0, -REST
    for i in np.flatnonzero(scores > level):
        if i - last >= REST:
            n, last = n + 1, i
    return n


def level_for(streams: list, per_hour: float) -> float:
    """The lowest score threshold with at most `per_hour` false wakes in these runs of scores."""
    allowed = int(per_hour * sum(map(len, streams)) * HOP / RATE / 3600)
    tops = np.unique(np.concatenate([np.sort(s)[-400:] for s in streams]))
    lo, hi = 0, len(tops) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if sum(false_wakes(s, tops[mid]) for s in streams) <= allowed:
            hi = mid
        else:
            lo = mid + 1
    return float(tops[lo])


def build(mean, std, seed):
    import keras
    from keras import layers as L
    keras.utils.set_random_seed(seed)
    x = inp = keras.Input((WINDOWS, 96), batch_size=None)
    x = L.Rescaling(1 / std, -mean / std)(x)
    x = L.SpatialDropout1D(0.2)(L.GaussianNoise(0.3)(x))     # heavy noise and dropout: without them it soon learns the voices instead of the phrase
    for width in (96, 64):
        x = L.Dropout(0.4)(L.Conv1D(width, 3, activation="relu")(x))
    x = L.Dropout(0.4)(L.Dense(64, activation="relu")(L.Flatten()(x)))
    return keras.Model(inp, L.Dense(1)(x))              # the logit


def load(folder: Path, phrase: str):
    voices = {"train": ([], []), "keep": ([], [])}
    for p in sorted((folder / phrase).glob("voice-*[0-9].npz")):
        with np.load(p) as z:
            part = voices["keep" if int(p.stem.split("-")[1]) % 10 == 0 else "train"]
            part[0].append(z["wake"])
            part[1].append(z["near"])
    streams = {"train": [], "keep": []}
    for p in sorted(folder.glob("stream-*.npy")):
        streams["keep" if zlib.crc32(p.stem.encode()) % 6 == 0 else "train"].append(np.load(p))
    return {k: tuple(map(np.concatenate, v)) for k, v in voices.items()}, streams


def export(model, shift: float, path: Path):
    import keras
    import tensorflow as tf
    final = model.layers[-1]
    w, b = final.get_weights()
    final.set_weights([w, b - shift])
    fixed = keras.Input((WINDOWS, 96), batch_size=1)
    whole = keras.Model(fixed, keras.layers.Activation("sigmoid")(model(fixed, training=False)))
    with tempfile.TemporaryDirectory() as d:
        whole.export(d, format="tf_saved_model", verbose=False)
        blob = tf.lite.TFLiteConverter.from_saved_model(d).convert()
    probe = np.random.default_rng(0).normal(0, 10, (1, WINDOWS, 96)).astype(np.float32)
    lite = tf.lite.Interpreter(model_content=blob)
    lite.allocate_tensors()
    lite.set_tensor(lite.get_input_details()[0]["index"], probe)
    lite.invoke()
    got, want = lite.get_tensor(lite.get_output_details()[0]["index"]), whole(probe, training=False).numpy()
    if got.shape != (1, 1) or abs(got - want).max() > 1e-3:
        raise SystemExit(f"the saved model answers {got}, the trained one {want}")
    path.write_bytes(blob)
    final.set_weights([w, b])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data", type=Path)
    ap.add_argument("--phrase", required=True, choices=PHRASES)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--steps", type=int, default=10000)
    ap.add_argument("--per-hour", type=float, default=0.5)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    import keras
    import tensorflow as tf
    voices, streams = load(a.data / "features", a.phrase)
    wake, near = voices["train"]
    flat = np.concatenate(streams["train"])
    starts = np.concatenate([np.arange(o, o + len(s) - WINDOWS) for o, s in zip(np.cumsum([0] + [len(s) for s in streams["train"]]), streams["train"])])
    hours = {k: sum(map(len, v)) * HOP / RATE / 3600 for k, v in streams.items()}
    print(f"wake {len(wake)}, near {len(near)}, ordinary sound {hours['train']:.1f} h; kept aside: {len(voices['keep'][0])} wake, {hours['keep']:.1f} h", flush=True)
    rng = np.random.default_rng(a.seed)
    some = flat[rng.integers(0, len(flat), 100000)].astype(np.float32)
    model = build(some.mean(0), some.std(0) + 1e-3, a.seed)
    rate = keras.optimizers.schedules.CosineDecay(2e-4, a.steps, warmup_target=1e-3, warmup_steps=300)
    opt = keras.optimizers.AdamW(rate, weight_decay=1e-3)
    look = np.arange(WINDOWS)
    calm = [tf.Variable(v, trainable=False) for v in model.trainable_variables]      # a running average of the weights: steadier than the last step

    @tf.function
    def step(x, y, w):
        with tf.GradientTape() as tape:
            z = model(x, training=True)[:, 0]
            smooth = y * 0.98 + 0.01
            loss = tf.reduce_sum(w * tf.nn.sigmoid_cross_entropy_with_logits(smooth, z)) / tf.reduce_sum(w)
        opt.apply_gradients(zip(tape.gradient(loss, model.trainable_variables), model.trainable_variables))
        for slow, v in zip(calm, model.trainable_variables):
            slow.assign(0.995 * slow + 0.005 * v)
        return loss

    score = tf.function(lambda x: model(x, training=False)[:, 0], reduce_retracing=True)

    def run(x):
        return np.concatenate([score(tf.constant(x[i:i + 8192].astype(np.float32))).numpy() for i in range(0, len(x), 8192)])

    def run_stream(s):
        return run(np.lib.stride_tricks.sliding_window_view(s, WINDOWS, axis=0).transpose(0, 2, 1))

    B = (384, 384, 1024, 256)                               # wake, near misses, ordinary sound, ordinary sound that fooled it
    y = np.concatenate([np.ones(B[0]), np.zeros(sum(B[1:]))]).astype(np.float32)
    w = np.concatenate([np.full(B[0], 2.0), np.full(B[1], 1.0), np.full(B[2] + B[3], 1.0)]).astype(np.float32)
    hard, best = starts, (9.0, None, 0.0)
    for n in range(1, a.steps + 1):
        pick = np.concatenate([rng.choice(starts, B[2]), rng.choice(hard, B[3])])
        x = np.concatenate([wake[rng.integers(0, len(wake), B[0])], near[rng.integers(0, len(near), B[1])], flat[pick[:, None] + look]]).astype(np.float32)
        loss = step(tf.constant(x), tf.constant(y), tf.constant(w))
        if n % (a.steps // 10) == 0:
            raw = [v.numpy() for v in model.trainable_variables]
            for v, slow in zip(model.trainable_variables, calm):
                v.assign(slow)
            kept = [run_stream(s) for s in streams["keep"]]
            level = level_for(kept, a.per_hour)
            miss = float((run(voices["keep"][0]).reshape(-1, FIRING).max(axis=1) <= level).mean())
            fooled = float((run(voices["keep"][1]) > level).mean())
            if miss + fooled < best[0]:
                best = (miss + fooled, model.get_weights(), level)
            print(f"step {n}: loss {float(loss):.4f}; at {a.per_hour} false wakes an hour (level {level:.2f}) misses {miss:.1%} of phrases, near-miss windows {fooled:.1%}", flush=True)
            z = np.concatenate([run(flat[starts[i:i + 65536, None] + look]) for i in range(0, len(starts), 65536)])
            hard = starts[np.argsort(z)[-20000:]]
            for v, back in zip(model.trainable_variables, raw):
                v.assign(back)
    model.set_weights(best[1])
    export(model, best[2], a.out)
    a.out.with_suffix(".json").write_text(json.dumps({"phrase": a.phrase, "steps": a.steps, "seed": a.seed, "per_hour": a.per_hour, "level": best[2], "kept_aside_error": best[0]}) + "\n")
    print(f"wrote {a.out} ({a.out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
