#!/usr/bin/env python3
"""Wake STT gate: check each wake word with Parakeet before (on) or after (shadow) the ack.

The stock openWakeWord "hey_jarvis" model (threshold 0.5) false-wakes on TV speech, and no score cutoff separates
the false wakes from the real ones. On each wake the listener sends the last ECHO_WAKE_GATE_RING_S seconds of mic
audio (default 1.6, held in memory only) to the Wyoming Parakeet STT it already uses, with a short timeout
(ECHO_WAKE_GATE_TIMEOUT_S, default 1.0), and checks whether the transcript sounds like the wake phrase.

ECHO_WAKE_STT_GATE:
  off      (default) nothing changes; no STT call, no new log fields.
  shadow   the wake behaves exactly as before (ack, capture); the check runs in the background after the ack and
           only adds gate_match (true / false / null) and gate_ms to the wake log row.
  on       the check runs before the ack. No match: the wake is dropped silently (no ack, no glow, no ducking, no
           capture) and logged with outcome "gate_reject". STT error, timeout or busy server: fail open (the wake
           goes ahead, gate_match null). Tap to talk never goes through the gate.

Privacy: the audio is never written to disk and the transcript is never logged or returned; only the match
result and the latency leave this module. Standard library only (the listener runs under python3 -I).
"""
import asyncio
import difflib
import os
import re
import time

from echo_wakename import NAME

MODES = ("off", "shadow", "on")


def _mode(v):
    v = (v or "off").strip().lower()
    return v if v in MODES else "off"


def _float(v, default, lo, hi):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, x))


MODE = _mode(os.environ.get("ECHO_WAKE_STT_GATE"))
RING_S = _float(os.environ.get("ECHO_WAKE_GATE_RING_S"), 1.6, 0.4, 4.0)
TIMEOUT_S = _float(os.environ.get("ECHO_WAKE_GATE_TIMEOUT_S"), 1.0, 0.2, 5.0)

# How Parakeet writes "hey jarvis" (and near misses). "hey" alone is not enough.
# With another name (echo_wakename.py) its spellings have become "jarvis" already, and "travis" or "service" mean nothing.
WAKE_WORDS = frozenset("jarvis travis service jarvas jarvus jervis".split() if NAME.is_jarvis else ["jarvis"])
PARTIAL = "arvis"
FUZZY_RATIO = 0.8          # difflib ratio against "jarvis": one letter added, dropped or changed


def ring_chunks(chunk_s, ring_s=None):
    """Chunks the gate ring holds (at least one)."""
    return max(1, int(round((RING_S if ring_s is None else ring_s) / chunk_s)))


def _word_ok(t):
    if t in WAKE_WORDS:
        return True
    if not NAME.is_jarvis:
        return False
    if PARTIAL in t:
        return True
    return 5 <= len(t) <= 8 and difflib.SequenceMatcher(None, t, "jarvis").ratio() >= FUZZY_RATIO


def matches(text):
    """True when the transcript contains the wake phrase or a near miss of it (case-insensitive, by token)."""
    toks = re.findall(r"[a-z]+", (NAME.at_wake(text) or "").lower())
    if any(_word_ok(t) for t in toks):
        return True
    return any((a + b) in WAKE_WORDS for a, b in zip(toks, toks[1:]))     # "jar vis"


def after(text):
    """What was said after the wake phrase; the phrase itself when nothing was, and None when the transcript does not have it.
    "service" is how the phrase is written now and then, but also a word of its own: it counts only after "hey" or as the first word."""
    text = NAME.at_wake(text)
    toks = list(re.finditer(r"[a-z]+", (text or "").lower()))
    found = []          # (is there a "hey" before it, where the phrase starts, where it ends)
    for i, m in enumerate(toks):
        hey = i > 0 and toks[i - 1].group() in ("hey", "hi", "ok", "okay")
        end = None
        if _word_ok(m.group()) and (m.group() != "service" or hey or i == 0):
            end = m.end()
        elif i + 1 < len(toks) and m.group() + toks[i + 1].group() in WAKE_WORDS:       # "jar vis"
            end = toks[i + 1].end()
        if end is not None:
            found.append((hey, toks[i - 1].start() if hey else m.start(), end))
    if not found:
        return None
    _hey, start, end = next((f for f in reversed(found) if f[0]), found[0])
    rest = text[end:].lstrip(" \t\n,.!?")
    return rest if re.search(r"[A-Za-z0-9]", rest) else text[start:].strip()


async def check(pcm, stt, timeout=None, clock=time.monotonic):
    """(match, ms). match is True / False, or None when the STT failed, timed out or there was no audio.
    stt: async function pcm -> transcript (the listener's transcribe()). The transcript is dropped here."""
    t0 = clock()
    match = None
    if pcm:
        try:
            match = matches(await asyncio.wait_for(stt(pcm), TIMEOUT_S if timeout is None else timeout))
        except Exception:
            match = None
    return match, int(round((clock() - t0) * 1000))
