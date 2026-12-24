"""Host-side pre-EQ for audio the listener sends to the Echo Show 5 speaker (TTS replies, ack, chime).

Server offload: the host shapes the sound before it is uploaded, so the Echo does no extra work.
The listener calls process_wav() in play_wav() and install_chime() unless ECHO_PREEQ=off.
Needs numpy (system python-numpy); without it, or on any error, the WAV passes through unchanged.

What it does to a 16-bit PCM WAV (bytes in, bytes out):
  1. 24 kHz / 16 kHz -> 48 kHz (the Echo's mixer rate) with a long windowed-sinc interpolator, so
     Android's resampler is not used (other rates stay as they are).
  2. A cascade of RBJ biquads read from a JSON file, applied as an FIR of the cascade's impulse
     response (FFT convolution). Boosts are clamped to +3 dB.
  3. A fixed gain (the file's "gain_db", default 0; never above +6 dB), then a look-ahead peak limiter
     at -1 dBFS that only acts on the blocks that would go over. Fixed gain, not per-clip
     normalisation: every part of a streamed reply gets the same level, so the seams do not jump.
  4. The output is as long as the input (in seconds); a 10 ms fade at the very end, so no clip ends
     in a click.

EQ file: ECHO_PREEQ_FILE, else preeq.json next to this module:
  {"filters": [{"type": "hpf", "f": 100, "q": 0.707}, {"type": "peak", "f": 150, "q": 2.4, "g": -6}],
   "gain_db": 0.0, "note": "..."}
Types: hpf, lpf, peak, lowshelf, highshelf. Missing or broken file -> resampling and limiter only.
Designed from a measurement by a sweep recorded with the Echo's own microphone.
"""
import json
import math
import os
import struct

import numpy as np

EQ_FILE = os.environ.get("ECHO_PREEQ_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "preeq.json")
MAX_BOOST_DB = 3.0
MAX_GAIN_DB = 6.0
CEIL_DBFS = -1.0
IR_LEN = 8192          # FIR length for the biquad cascade at 48 kHz (170 ms)
TAIL = 0               # FIR tail kept after the input ends: none, so a clip keeps its length and the
                       # listener's seam timing (secs - trailing silence) is unchanged; Kokoro clips end
                       # in ~0.2 s of silence, where the filter's ringing has died out
FADE_S = 0.010
LIM_BLOCK_S = 0.0025   # limiter block (look-ahead is one block each side)
LIM_RELEASE_S = 0.050
_cache = {}
_eq = {"path": None, "mtime": None, "doc": {}}


# ---------- biquads (RBJ Audio EQ Cookbook) ----------

def biquad(kind, f, fs, q=0.707, g=0.0):
    g = min(float(g), MAX_BOOST_DB)
    A = 10 ** (g / 40)
    w = 2 * math.pi * f / fs
    c, s = math.cos(w), math.sin(w)
    al = s / (2 * q)
    if kind == "hpf":
        b = [(1 + c) / 2, -(1 + c), (1 + c) / 2]; a = [1 + al, -2 * c, 1 - al]
    elif kind == "lpf":
        b = [(1 - c) / 2, 1 - c, (1 - c) / 2]; a = [1 + al, -2 * c, 1 - al]
    elif kind == "peak":
        b = [1 + al * A, -2 * c, 1 - al * A]; a = [1 + al / A, -2 * c, 1 - al / A]
    elif kind == "lowshelf":
        r = 2 * math.sqrt(A) * al
        b = [A * ((A + 1) - (A - 1) * c + r), 2 * A * ((A - 1) - (A + 1) * c), A * ((A + 1) - (A - 1) * c - r)]
        a = [(A + 1) + (A - 1) * c + r, -2 * ((A - 1) + (A + 1) * c), (A + 1) + (A - 1) * c - r]
    elif kind == "highshelf":
        r = 2 * math.sqrt(A) * al
        b = [A * ((A + 1) + (A - 1) * c + r), -2 * A * ((A - 1) + (A + 1) * c), A * ((A + 1) + (A - 1) * c - r)]
        a = [(A + 1) - (A - 1) * c + r, 2 * ((A - 1) - (A + 1) * c), (A + 1) - (A - 1) * c - r]
    else:
        raise ValueError(kind)
    return [x / a[0] for x in b], [1.0, a[1] / a[0], a[2] / a[0]]


def _run_biquad(x, b, a):
    y = np.zeros_like(x)
    z1 = z2 = 0.0
    b0, b1, b2 = b; _, a1, a2 = a
    for i, v in enumerate(x):
        o = b0 * v + z1
        z1 = b1 * v - a1 * o + z2
        z2 = b2 * v - a2 * o
        y[i] = o
    return y


def load_doc(path=None):
    """The EQ file as a dict (re-read when its mtime changes). {} when missing or broken."""
    path = path or EQ_FILE
    try:
        mt = os.stat(path).st_mtime
    except OSError:
        return {}
    if _eq["path"] != path or _eq["mtime"] != mt:
        try:
            with open(path) as f:
                doc = json.load(f)
            if not isinstance(doc, dict):
                doc = {}
        except (OSError, ValueError):
            doc = {}
        _eq.update(path=path, mtime=mt, doc=doc)
    return _eq["doc"]


def load_eq(path=None):
    return list(load_doc(path).get("filters", []))


def cascade_ir(filters, fs, n=IR_LEN):
    key = (json.dumps(filters, sort_keys=True), fs, n)
    if key not in _cache:
        h = np.zeros(n); h[0] = 1.0
        for flt in filters:
            b, a = biquad(flt["type"], flt["f"], fs, flt.get("q", 0.707), flt.get("g", 0.0))
            h = _run_biquad(h, b, a)
        _cache[key] = h
    return _cache[key]


def response_db(filters, fs, freqs):
    """Exact magnitude response of the cascade (for plots and checks)."""
    z = np.exp(-1j * 2 * np.pi * np.asarray(freqs, dtype=float) / fs)
    H = np.ones_like(z)
    for flt in filters:
        b, a = biquad(flt["type"], flt["f"], fs, flt.get("q", 0.707), flt.get("g", 0.0))
        H *= (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
    return 20 * np.log10(np.abs(H) + 1e-15)


# ---------- resampling, limiter, peaks ----------

def _sinc_lowpass(up, taps_per_phase=64, beta=9.0):
    n = up * taps_per_phase
    t = (np.arange(n) - (n - 1) / 2) / up
    return np.sinc(t) * np.kaiser(n, beta)   # unity DC gain per phase -> gain `up` overall


def upsample_int(x, up):
    """Integer-ratio upsampling (zero-stuff + windowed sinc). Stopband > 90 dB."""
    if up == 1:
        return x
    h = _sinc_lowpass(up)
    z = np.zeros(len(x) * up); z[::up] = x
    y = fftconv(z, h)
    d = (len(h) - 1) // 2
    return y[d:d + len(z)]


def fftconv(x, h):
    n = len(x) + len(h) - 1
    N = 1 << (n - 1).bit_length()
    return np.fft.irfft(np.fft.rfft(x, N) * np.fft.rfft(h, N), N)[:n]


def true_peak(x, os_factor=4):
    if len(x) == 0:
        return 0.0
    return float(np.max(np.abs(upsample_int(x, os_factor))))


def limit(y, fs, ceil_dbfs=CEIL_DBFS):
    """Look-ahead block peak limiter on (frames, ch). Gain is 1 wherever the signal stays under the
    ceiling; elsewhere it dips just enough, with a one-block look-ahead and a 50 ms release."""
    lim = 10 ** (ceil_dbfs / 20)
    n = y.shape[0]
    if n == 0:
        return y
    blk = max(1, int(fs * LIM_BLOCK_S))
    nb = -(-n // blk)
    pad = np.zeros((nb * blk, y.shape[1])); pad[:n] = y
    peaks = np.abs(pad).reshape(nb, blk, -1).max(axis=(1, 2))
    if peaks.max() <= lim:
        return y
    g = np.minimum(1.0, lim / np.maximum(peaks, 1e-12))
    g = np.minimum(g, np.minimum(np.r_[g[1:], 1.0], np.r_[1.0, g[:-1]]))      # look-ahead / hold
    rel = 1 - math.exp(-LIM_BLOCK_S / LIM_RELEASE_S)
    for i in range(1, nb):                                                     # release only
        g[i] = min(g[i], g[i - 1] + (1 - g[i - 1]) * rel)
    centers = (np.arange(nb) + 0.5) * blk
    gs = np.interp(np.arange(n), centers, g)
    out = y * gs[:, None]
    return np.clip(out, -lim, lim)       # interpolation keeps it under; the clip is only a guard


# ---------- WAV in / out ----------

def read_wav(wav):
    if wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ValueError("not a WAV")
    pos, fmt, data = 12, None, None
    while pos + 8 <= len(wav):
        cid, size = wav[pos:pos + 4], struct.unpack("<I", wav[pos + 4:pos + 8])[0]
        body = wav[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", body[:16])
        elif cid == b"data":
            data = body
        pos += 8 + size + (size & 1)
    if fmt is None or data is None:
        raise ValueError("no fmt/data chunk")
    tag, ch, rate, _, _, bits = fmt
    if tag != 1 or bits != 16:
        raise ValueError("need 16-bit PCM")
    x = np.frombuffer(data[:len(data) // (2 * ch) * 2 * ch], "<i2").astype(np.float64) / 32768.0
    return x.reshape(-1, ch), rate


def write_wav(x, rate):
    ch = x.shape[1]
    pcm = np.clip(np.round(x * 32767.0), -32768, 32767).astype("<i2").tobytes()
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, ch, rate, rate * ch * 2, ch * 2, 16) +
            b"data" + struct.pack("<I", len(pcm)) + pcm)


def process(x, rate, filters=None, gain_db=None, tail=TAIL):
    """x: float array (frames, channels). Returns (y, rate_out)."""
    doc = load_doc() if filters is None or gain_db is None else {}
    filters = list(doc.get("filters", [])) if filters is None else filters
    gain_db = float(doc.get("gain_db", 0.0)) if gain_db is None else float(gain_db)
    gain = 10 ** (min(gain_db, MAX_GAIN_DB) / 20)
    up = {24000: 2, 16000: 3, 48000: 1}.get(rate, 1)
    rate_out = rate * up
    chans = []
    for c in range(x.shape[1]):
        v = upsample_int(x[:, c], up) if up > 1 else x[:, c].copy()
        if filters:
            ir = cascade_ir(filters, rate_out)
            v = fftconv(v, ir)[:len(v) + tail]
        chans.append(v * gain)
    y = np.stack(chans, axis=1)
    nf = min(len(y), int(FADE_S * rate_out))
    if nf > 1:
        y[-nf:] *= (0.5 + 0.5 * np.cos(np.pi * np.arange(nf) / (nf - 1)))[:, None]
    return limit(y, rate_out), rate_out


def process_wav(wav, filters=None, gain_db=None):
    """WAV bytes -> pre-EQ'd 48 kHz WAV bytes. Returns the input unchanged on any error."""
    try:
        x, rate = read_wav(wav)
        if len(x) == 0:
            return wav
        y, r = process(x, rate, filters, gain_db)
        return write_wav(y, r)
    except Exception:
        return wav


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3:
        sys.exit("usage: echo_preeq.py in.wav out.wav")
    src = open(sys.argv[1], "rb").read()
    out = process_wav(src)
    open(sys.argv[2], "wb").write(out)
    xi, ri = read_wav(src); xo, ro = read_wav(out)
    print(f"{ri} Hz -> {ro} Hz, true peak in {20*np.log10(true_peak(xi[:,0])+1e-12):.2f} dBFS, "
          f"out {20*np.log10(true_peak(xo[:,0])+1e-12):.2f} dBFS, filters: {len(load_eq())}")
