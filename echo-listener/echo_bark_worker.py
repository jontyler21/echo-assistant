#!/usr/bin/env python3
"""YAMNet dog-sound scorer for echo_bark. Runs in the echo-bark-venv with the network cut off.

stdin: blocks of 15600 samples (0.975 s) of 16 kHz mono s16le. stdout: one JSON line per block,
{"dog": 0.0-1.0, "bark": 0.0-1.0, "whine": 0.0-1.0, "top": class number}; started with the argument
"all" it adds "all": the 521 class scores (echo_ears uses them). Nothing is stored.
Install: python -m venv echo-bark-venv; pip install --require-hashes -r bark-requirements.lock
"""
import hashlib
import json
import os
import sys

MODEL = os.environ.get("ECHO_BARK_MODEL") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", "yamnet", "yamnet.tflite")   # Google MediaPipe, 2026-12-08
SHA256 = "4d8b4a53282dc83ef04e3e7dbc4fbc98082e34e44ed798e16c3a0cdd4c584faf"
SAMPLES = 15600
DOG = (69, 70, 71, 72, 73, 75)   # Dog, Bark, Yip, Howl, Bow-wow, Whimper (dog)
BARK = (70, 71, 73)              # Bark, Yip, Bow-wow
WHINE = (72, 75)                 # Howl, Whimper (dog): a real whine scored mostly as Howl


def main():
    every = "all" in sys.argv[1:]
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)   # library chatter must not corrupt the protocol
    with open(MODEL, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != SHA256:
            raise SystemExit("model file changed")
    import numpy as np
    from ai_edge_litert.interpreter import Interpreter
    net = Interpreter(model_path=MODEL, num_threads=1)
    net.allocate_tensors()
    inp, res = net.get_input_details()[0], net.get_output_details()[0]
    while True:
        block = sys.stdin.buffer.read(SAMPLES * 2)
        if len(block) < SAMPLES * 2:
            return
        wave = np.frombuffer(block, dtype="<i2").astype(np.float32) / 32768.0
        net.set_tensor(inp["index"], wave.reshape(inp["shape"]))
        net.invoke()
        scores = net.get_tensor(res["index"]).reshape(-1)
        best = {k: float(max(scores[i] for i in ids)) for k, ids in (("dog", DOG), ("bark", BARK), ("whine", WHINE))}
        if every:
            best["all"] = [round(float(x), 3) for x in scores]
        out.write(json.dumps({**best, "top": int(scores.argmax())}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
