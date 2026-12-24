#!/usr/bin/env python3
"""Client for echo_ocr_worker: one long-lived sandboxed process. Any failure returns "" (nothing gets pressed)."""
from __future__ import annotations

import json
import os
import select
import struct
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.environ.get("ECHO_OCR_PYTHON", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "venvs", "ocr", "bin", "python"))
CMD = ["bwrap", "--unshare-net", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
       "--tmpfs", "/tmp", "--", PYTHON, "-u", os.path.join(HERE, "echo_ocr_worker.py")]
TIMEOUT_S = 20


class OCR:
    def __init__(self, cmd=None, timeout=TIMEOUT_S, log=None):
        self.cmd, self.timeout, self.log = cmd or CMD, timeout, log or (lambda m: None)
        self.proc, self.lock = None, threading.Lock()

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None

    def read(self, png: bytes) -> str:
        with self.lock:
            try:
                if self.proc is None or self.proc.poll() is not None:
                    self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.DEVNULL, bufsize=0)
                self.proc.stdin.write(struct.pack(">I", len(png)) + png)
                line, end = b"", time.monotonic() + self.timeout
                while not line.endswith(b"\n"):
                    left = end - time.monotonic()
                    if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                        raise TimeoutError
                    chunk = os.read(self.proc.stdout.fileno(), 65536)
                    if not chunk:
                        raise EOFError
                    line += chunk
                return str(json.loads(line)["text"])
            except (OSError, ValueError, KeyError, EOFError) as e:  # TimeoutError is an OSError
                self.log(f"ocr: {type(e).__name__}")
                self.close()  # a late answer must never be read as the next screen
                return ""
