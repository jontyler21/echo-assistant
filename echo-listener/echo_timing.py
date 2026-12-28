#!/usr/bin/env python3
"""Timing log: one JSON line of numbers per spoken request, kept longer than the service log, to see what makes a reply slow.

  python3 -I echo_timing.py          median, 90th percentile and maximum of every stage, then of each kind of request

  ts, route, how, stt   when; which part answered; how the end of speech was found (early / vad); which transcript was used
  gate_ms               checking the wake phrase before the "Yes?" (echo_wakegate.py)
  wake_ms, speech_ms    last loud sound -> wake word found; length of what was said
  endpoint_ms, stt_ms   waiting for the end of speech; waiting for the transcript after it
  brain_ms              the local model choosing what to do (echo_brain.py)
  ha_ms, claude_ms, nav_ms, local_ms, tier_ms    Home Assistant, Claude, opening a page, the local model's or the tier's answer
  music_ms              Spotify on the Echo: finding what to play and starting it, also waiting for its player to come online
  tts_ms, tts_cached, parts   making the voice of the first part of the reply; whether it was ready; number of parts
  publish_ms, play_ms   handing the sound to the Echo; until it was heard
  to_publish_ms, to_sound_ms  end of speech -> reply handed over, -> reply heard

Privacy: only the numbers and fixed names above are copied, never words that were said or answered. File mode 600, directory 700;
it rolls at 1 MB and keeps three old files. ECHO_TIMING_LOG=off turns it off. Standard library only.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # python3 -I leaves the script's folder out
import echo_wakelog  # noqa: E402

ENABLED = os.environ.get("ECHO_TIMING_LOG", "on").strip().lower() not in ("0", "off", "false", "no")
PATH = os.path.expanduser(os.environ.get("ECHO_TIMING_PATH", "~/.local/state/echo-listener/timings.jsonl"))
STAGES = ("gate_ms", "wake_ms", "speech_ms", "endpoint_ms", "stt_ms", "brain_ms", "ha_ms", "claude_ms", "nav_ms", "local_ms",
          "tier_ms", "music_ms", "tts_ms", "publish_ms", "play_ms")
TOTALS = ("to_publish_ms", "to_sound_ms")
_NAME = re.compile(r"[a-z0-9_.:-]{1,40}")


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) != float("inf")


def _name(x):
    """A fixed name such as "brain:timer". Anything else (spaces, capitals, long) could be words: "other"."""
    return x if isinstance(x, str) and _NAME.fullmatch(x) else "other"


def totals(lat):
    """End of speech -> reply handed over, and -> heard, in ms, as far as they are known."""
    if not (_number(lat.get("t_pub")) and _number(lat.get("t_voice_end"))):
        return {}
    out = {"to_publish_ms": (lat["t_pub"] - lat["t_voice_end"]) * 1000}
    if _number(lat.get("play_ms")):
        out["to_sound_ms"] = out["to_publish_ms"] + lat["play_ms"]
    return out


def build_row(lat, now=None):
    """The JSON row for one request. lat: the listener's timing dict. Unknown keys are left out, so nothing slips in."""
    row = {"ts": round(time.time() if now is None else now, 3), "route": _name(lat.get("route"))}
    row.update({k: _name(lat[k]) for k in ("how", "stt") if lat.get(k)})
    row.update({k: round(lat[k]) for k in STAGES if _number(lat.get(k))})
    row.update({k: round(v) for k, v in totals(lat).items()})
    if "tts_ms" in row:
        row["tts_cached"] = bool(lat.get("tts_cached"))
        row["parts"] = int(lat["parts"]) if _number(lat.get("parts")) else 1
    return row


_default = None


def write(row):
    global _default
    if _default is None:
        _default = echo_wakelog.WakeLog(PATH)
    _default.write(row)


def read(path=None, keep=echo_wakelog.KEEP):
    """All rows, oldest file first. A line cut off by a crash is skipped."""
    path = path or PATH
    rows = []
    for p in [f"{path}.{i}" for i in range(keep, 0, -1)] + [path]:
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except FileNotFoundError:
            continue
    return rows


def summary(values):
    """(count, median, 90th percentile, maximum); nearest rank, so every figure was really measured."""
    v = sorted(values)
    at = lambda pct: v[max(0, -(-len(v) * pct // 100) - 1)]
    return len(v), at(50), at(90), v[-1]


def report(rows):
    def line(name, values):
        n, mid, high, top = summary(values)
        return f"{name:<24}{n:>7}{mid:>9}{high:>9}{top:>9}"
    if not rows:
        return "No timings yet: they are written after each spoken request."
    out = [f"{len(rows)} requests", f"{'ms':<24}{'count':>7}{'median':>9}{'90 %':>9}{'max':>9}"]
    for k in STAGES + TOTALS:
        values = [r[k] for r in rows if _number(r.get(k))]
        if values:
            out.append(line(k[:-3], values))
    by = {}
    for r in rows:
        total = r.get("to_sound_ms", r.get("to_publish_ms"))
        if _number(total):
            by.setdefault(str(r.get("route")), []).append(total)
    if by:
        out += ["", "end of speech -> reply, by kind of request"]
        out += [line(k, v) for k, v in sorted(by.items(), key=lambda kv: -summary(kv[1])[1])]
    return "\n".join(out)


if __name__ == "__main__":
    print(report(read()))
