#!/usr/bin/env python3
"""RapidOCR helper for echo_tv_screen. Runs in the echo-ocr-venv with the network cut off.

stdin: 4-byte big-endian length + gzipped Android `screencap` output (or PNG bytes). stdout: one JSON line per image, {"text": "..."}.
Install: uv venv; uv pip install -r ocr-requirements.lock --require-hashes --only-binary :all:
"""
import gzip
import json
import os
import struct
import sys

WIDTH = 1280  # 2026-12-05 benchmark: no words lost at this width, ~0.7 s per screen


def raw_pixels(data):
    """(width, height, RGBA bytes) from raw screencap output: 12 or 16 byte header, then pixels. The TCL adds log
    text around the image (65 bytes after it, 2026-12-05), so the header is searched for and extra bytes ignored."""
    for w, h in ((1920, 1080), (1280, 720), (3840, 2160)):
        i, n = data.find(struct.pack("<II", w, h)), w * h * 4
        if i < 0 or len(data) < i + 12 + n:
            continue
        # the 4th header word (colour space) is small; in a 12 byte header it would be a pixel with alpha 255
        head = 16 if data[i + 15:i + 16] == b"\x00" else 12
        if len(data) >= i + head + n:
            return w, h, data[i + head:i + head + n]
    raise ValueError("not a screencap")


def main():
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)  # library chatter must not corrupt the protocol
    import onnxruntime
    onnxruntime.disable_telemetry_events()
    import cv2
    import numpy as np
    from rapidocr import RapidOCR
    # 4 threads: 0.8 s per screen against 1.4 s with the default (16 cores), 2026-12-05
    engine = RapidOCR(params={"Global.log_level": "error", "EngineConfig.onnxruntime.intra_op_num_threads": 4})
    inp = sys.stdin.buffer
    while True:
        head = inp.read(4)
        if len(head) < 4:
            return
        data = inp.read(struct.unpack(">I", head)[0])
        text = ""
        try:
            if data[:2] == b"\x1f\x8b":
                w, h, px = raw_pixels(gzip.decompress(data))
                im = cv2.cvtColor(np.frombuffer(px, np.uint8).reshape(h, w, 4), cv2.COLOR_RGBA2BGR)
            else:
                im = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            if im.shape[1] > WIDTH:
                im = cv2.resize(im, (WIDTH, im.shape[0] * WIDTH // im.shape[1]), interpolation=cv2.INTER_AREA)
            text = " ".join(engine(im).txts or ())
        except Exception as e:  # an unreadable screen reads as empty, so nothing gets pressed
            print(f"ocr: {type(e).__name__}", file=sys.stderr)
        out.write(json.dumps({"text": text}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
