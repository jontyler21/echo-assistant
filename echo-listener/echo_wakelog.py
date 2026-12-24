#!/usr/bin/env python3
"""Wake-word evidence log: one JSON line per wake word, for tuning the false-wake rate later.

Wake score: the stock wyoming-openwakeword image sends only {"name", "timestamp"}. The wake
container now runs with a patched handler.py (echo-ops/containers/wake-patch, recreate-wake-patched.sh) that adds
"score" (the model probability on the detecting frame) and "score_max_since_last" (the highest probability seen
on any frame since the previous detection, which includes the rising frames of this same wake) to the Detection
event, and prints "WAKE_SCORE ... wall=<unix s>" to the container log. The listener takes the event fields; if
they are missing it looks for the WAKE_SCORE line in `docker logs --since 60s openwakeword` (score_from_logs).
Both are None with the stock image. The rest is metadata around each wake, measured by the listener:

  ts, wake, stream_s        when, which model, where in the wake stream
  score, score_max_since_last, score_src   the wake model's probability ("event", "log" or None)
  before_rms_dbfs / before_peak_dbfs   level of the ~1 s of mic audio before the detection
  after_rms_dbfs / after_peak_dbfs     level of the ~1 s after it (includes the "Yes?" ack if it played)
  floor_rms, wake_ms        the VAD noise floor; ms from the last loud chunk to the detection
  since_tts_s               seconds since the Echo last finished speaking (negative: it was still speaking)
  music, tv_on, volume      Spotify was playing at the wake; a TV reported "on" in HA; the Echo's music volume
  heard, words, route, ha_code, tier_reason, spoke, outcome    what followed
  gate_match, gate_ms       wake STT gate (echo_wakegate.py, shadow or on only): the transcript sounded like the
                            wake phrase (true / false / null = STT failed or timed out) and the check's ms.
                            Outcome "gate_reject": the gate (on) dropped the wake before the ack.

Privacy: levels only, never audio, never a transcript (only its word count). The directory is mode 700
and the file mode 600. The file rolls at 1 MB, keeping wakes.jsonl.1 .. .3.
ECHO_WAKELOG=off turns it off. Standard library only (the listener runs under python3 -I).
"""
import array
import json
import math
import os
import re
import subprocess
import threading
import time

ENABLED = os.environ.get("ECHO_WAKELOG", "on").lower() not in ("0", "off", "false", "no")
PATH = os.path.expanduser(os.environ.get("ECHO_WAKELOG_PATH", "~/.local/state/echo-listener/wakes.jsonl"))
MAX_BYTES = 1024 * 1024
KEEP = 3
WINDOW_S = 1.0          # seconds of levels kept before and after the detection
FULL_SCALE = 32768.0

OUTCOMES = ("no_speech", "empty", "ignored", "command", "answered", "ha_reply", "silent", "gate_reject")
FALSE_WAKE = frozenset(("no_speech", "empty", "ignored", "ha_reply"))


def dbfs(x):
    """Linear 16-bit amplitude -> dBFS, floored at -120 (digital silence)."""
    return round(20 * math.log10(x / FULL_SCALE), 1) if x > 0 else -120.0


def chunk_levels(chunk):
    """(sum of squares, sample count, peak) of one 16-bit little-endian PCM chunk."""
    a = array.array("h", chunk)
    if not a:
        return 0.0, 0, 0
    return float(sum(x * x for x in a)), len(a), max(max(a), -min(a))


class Levels:
    """Running level stats over chunks (no audio kept, only three numbers)."""

    def __init__(self):
        self.ss, self.n, self.peak = 0.0, 0, 0

    def add(self, chunk):
        ss, n, pk = chunk_levels(chunk)
        self.ss += ss
        self.n += n
        self.peak = max(self.peak, pk)

    def as_dict(self, prefix):
        if not self.n:
            return {prefix + "_rms_dbfs": None, prefix + "_peak_dbfs": None}
        return {prefix + "_rms_dbfs": dbfs(math.sqrt(self.ss / self.n)), prefix + "_peak_dbfs": dbfs(self.peak)}


def levels_of(chunks, prefix):
    lv = Levels()
    for c in chunks:
        lv.add(c)
    return lv.as_dict(prefix)


def outcome(heard, route, spoke, answered=False):
    """What followed the wake. heard: the transcript (None = no command heard, "" = nothing transcribed).
    route: the listener's lat["route"] ("" when nothing routed). spoke: the Echo said something in this turn.
    answered: the local model or Claude gave the reply (lat["answer"]), not Home Assistant's no-match text."""
    route = route or ""
    if heard is None:
        return "no_speech"
    if not heard.strip():
        return "empty"
    if route.endswith(":ignored"):
        return "ignored"
    if route and not route.startswith("other"):
        return "command"            # a regex intent (music, nav, home, tv, timer ...) took it
    if route.startswith("other") and spoke:
        return "answered" if answered else "ha_reply"
    return "silent"


_SCORE_RE = re.compile(r"^WAKE_SCORE name=(\S+) prob=(\S+) max_since_last=(\S+) ts=\S+ wall=([0-9.]+)\s*$")
WAKE_CONTAINER = os.environ.get("ECHO_WAKE_CONTAINER", "openwakeword")


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return round(v, 4) if 0.0 <= v <= 1.0 else None


def score_fields(data):
    """score / score_max_since_last from a Detection event's data (None when the stock image sent it)."""
    data = data or {}
    s, m = _num(data.get("score")), _num(data.get("score_max_since_last"))
    return {"score": s, "score_max_since_last": m, "score_src": "event" if s is not None else None}


def parse_score_lines(text, wall, name=None, within=3.0):
    """The WAKE_SCORE line nearest to `wall` (unix s), at most `within` s away, as score fields; else None."""
    best = None
    for line in (text or "").splitlines():
        mt = _SCORE_RE.match(line.strip())
        if not mt or (name and mt.group(1) != name):
            continue
        dt = abs(float(mt.group(4)) - wall)
        if dt <= within and (best is None or dt < best[0]):
            best = (dt, _num(mt.group(2)), _num(mt.group(3)))
    if best is None or best[1] is None:
        return None
    return {"score": best[1], "score_max_since_last": best[2], "score_src": "log"}


def score_from_logs(wall, name=None, run=subprocess.run):
    """Fallback when the Detection event had no score: read the wake container's last 60 s of log (cheap; only
    the WAKE_SCORE lines are used). Any failure gives None fields."""
    empty = {"score": None, "score_max_since_last": None, "score_src": None}
    try:
        r = run(["docker", "logs", "--since", "60s", WAKE_CONTAINER], capture_output=True, text=True, timeout=5)
        got = parse_score_lines((r.stdout or "") + "\n" + (r.stderr or ""), wall, name)
    except Exception:
        return empty
    return got or empty


def words_of(text):
    return len(re.sub(r"[^a-z0-9' ]", " ", (text or "").lower()).split())


class WakeLog:
    """Appends one JSON object per line, rotating at max_bytes with `keep` old copies."""

    def __init__(self, path=PATH, max_bytes=MAX_BYTES, keep=KEEP):
        self.path, self.max_bytes, self.keep = path, max_bytes, keep
        self.lock = threading.Lock()

    def _rotate(self):
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        for i in range(self.keep - 1, 0, -1):
            src = f"{self.path}.{i}"
            if os.path.exists(src):
                os.replace(src, f"{self.path}.{i + 1}")
        os.replace(self.path, self.path + ".1")

    def write(self, row):
        line = json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n"
        with self.lock:
            d = os.path.dirname(self.path)
            os.makedirs(d, mode=0o700, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
            self._rotate()
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, line.encode())
            finally:
                os.close(fd)


_default = None


def default():
    global _default
    if _default is None:
        _default = WakeLog()
    return _default


def build_row(meta, heard, route, spoke, answered=False, ha_code=None, tier_reason=None, music=None, tv_on=None, volume=None,
              now=None):
    """The JSON row for one wake. meta: the dict the listener filled at the detection (see the module doc)."""
    row = {k: meta.get(k) for k in ("ts", "wake", "stream_s", "floor_rms", "wake_ms", "since_tts_s",
                                    "ack_skipped", "before_rms_dbfs", "before_peak_dbfs",
                                    "score", "score_max_since_last", "score_src")}
    row.update(meta.get("after") or {"after_rms_dbfs": None, "after_peak_dbfs": None})
    row.update({"heard": None if heard is None else ("text" if (heard or "").strip() else "empty"),
                "words": words_of(heard), "route": route or None, "ha_code": ha_code,
                "tier_reason": tier_reason, "spoke": bool(spoke), "music": music, "tv_on": tv_on,
                "volume": volume, "answered": answered or None, "outcome": outcome(heard, route, spoke, bool(answered)),
                "logged": round(time.time() if now is None else now, 3)})
    for k in ("gate_match", "gate_ms"):     # only when the wake STT gate ran (shadow / on)
        if k in meta:
            row[k] = meta[k]
    if meta.get("gate_reject"):
        row["outcome"] = "gate_reject"
    if meta.get("synthetic"):
        row["synthetic"] = True       # a test harness wake: wakes_report.py skips it
    return row
