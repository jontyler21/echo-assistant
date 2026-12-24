"""Echo cancellation for the Echo Show 5 mic stream (stdlib only: ctypes + array).

The Echo's FPGA SPI capture (pcmC0D22c, 4 channels) carries the two mics on ch0/ch1 and a
copy of the DAC playback (what the speaker plays: Spotify, the assistant's own replies) on
ch2 (= ch3). That copy is sample-locked to the mics (same frame clock, fixed 40-sample lag),
so it is an ideal echo reference. `spicap <dev> 16000 0 <gain_shift> <ref_shift>` (the new
5th argument) streams S16_LE stereo: L = mic mono (as before), R = reference.

Backends (both are official Arch packages already on the host; nothing is downloaded):
  - "aec3":  WebRTC AEC3 via libaec3shim.so (webrtc-audio-processing-1). Default.
  - "speex": speexdsp MDF echo canceller + residual echo suppressor (libspeexdsp.so.1).
  - "off":   pass-through (mic only).

Usage:
    aec = EchoCanceller.create()          # backend from ECHO_AEC env (default aec3, falls back to speex)
    clean = aec.process_stereo(chunk)     # chunk: interleaved S16 [mic, ref] pairs; returns mono S16 bytes
    clean = aec.process(mic_bytes, ref_bytes)
Any multiple of 160 samples per call works; leftovers are buffered (so output can lag
input by < 10 ms; with the listener's 80 ms chunks (1280 samples) nothing is buffered).
"""
import array
import ctypes
import ctypes.util
import os

FRAME = 160          # 10 ms at 16 kHz
RATE = 16000
HERE = os.path.dirname(os.path.abspath(__file__))


def split_stereo(chunk: bytes):
    """Interleaved S16 stereo -> (left bytes, right bytes)."""
    a = array.array("h", chunk)
    return a[0::2].tobytes(), a[1::2].tobytes()


class _Base:
    name = "off"

    def __init__(self):
        self._mic = bytearray()
        self._ref = bytearray()
        self.frames = 0
        self.ref_active_frames = 0

    def _frame(self, mic: bytes, ref: bytes) -> bytes:   # 320 bytes each -> 320 bytes
        return mic

    def process(self, mic: bytes, ref: bytes) -> bytes:
        if len(mic) != len(ref):
            raise ValueError("mic and ref must be the same length")
        self._mic += mic
        self._ref += ref
        out = bytearray()
        nb = FRAME * 2
        while len(self._mic) >= nb:
            m = bytes(self._mic[:nb]); r = bytes(self._ref[:nb])
            del self._mic[:nb]; del self._ref[:nb]
            self.frames += 1
            if any(r):
                self.ref_active_frames += 1
            out += self._frame(m, r)
        return bytes(out)

    def process_stereo(self, chunk: bytes) -> bytes:
        m, r = split_stereo(chunk)
        return self.process(m, r)

    def close(self):
        pass


class Passthrough(_Base):
    name = "off"


class SpeexAec(_Base):
    """speexdsp MDF + preprocessor residual echo suppression (denoise off by default:
    the wake word model was trained on un-denoised audio)."""
    name = "speex"

    def __init__(self, filter_ms=None, denoise=None, echo_suppress=None, echo_suppress_active=None):
        super().__init__()
        filter_ms = int(filter_ms or os.environ.get("ECHO_AEC_FILTER_MS", "128"))
        denoise = int(os.environ.get("ECHO_AEC_DENOISE", "0") if denoise is None else denoise)
        es = int(os.environ.get("ECHO_AEC_SUPPRESS", "-40") if echo_suppress is None else echo_suppress)
        esa = int(os.environ.get("ECHO_AEC_SUPPRESS_ACTIVE", "-15") if echo_suppress_active is None
                  else echo_suppress_active)
        lib = ctypes.CDLL(ctypes.util.find_library("speexdsp") or "libspeexdsp.so.1")
        lib.speex_echo_state_init.restype = ctypes.c_void_p
        lib.speex_echo_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_echo_cancellation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p]
        lib.speex_echo_state_destroy.argtypes = [ctypes.c_void_p]
        lib.speex_preprocess_state_init.restype = ctypes.c_void_p
        lib.speex_preprocess_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_preprocess_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_preprocess_run.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.speex_preprocess_state_destroy.argtypes = [ctypes.c_void_p]
        self.lib = lib
        self.st = lib.speex_echo_state_init(FRAME, filter_ms * RATE // 1000)
        rate = ctypes.c_int(RATE)
        lib.speex_echo_ctl(self.st, 24, ctypes.byref(rate))              # SPEEX_ECHO_SET_SAMPLING_RATE
        self.pp = lib.speex_preprocess_state_init(FRAME, RATE)
        def ctl(req, v):
            x = ctypes.c_int(v)
            lib.speex_preprocess_ctl(self.pp, req, ctypes.byref(x))
        ctl(0, denoise)      # SPEEX_PREPROCESS_SET_DENOISE
        ctl(2, 0)            # AGC off
        ctl(4, 0)            # VAD off
        ctl(8, 0)            # dereverb off
        ctl(20, es)          # SET_ECHO_SUPPRESS (dB, no near-end speech)
        ctl(22, esa)         # SET_ECHO_SUPPRESS_ACTIVE (dB, near-end speech present)
        lib.speex_preprocess_ctl(self.pp, 24, ctypes.c_void_p(self.st))  # SET_ECHO_STATE
        self._out = ctypes.create_string_buffer(FRAME * 2)

    def _frame(self, mic, ref):
        self.lib.speex_echo_cancellation(self.st, mic, ref, self._out)
        self.lib.speex_preprocess_run(self.pp, self._out)
        return self._out.raw

    def close(self):
        if self.st:
            self.lib.speex_preprocess_state_destroy(self.pp)
            self.lib.speex_echo_state_destroy(self.st)
            self.st = None


class Aec3(_Base):
    """WebRTC AEC3 (echo canceller + its own residual suppressor). AGC off; NS off by default."""
    name = "aec3"

    def __init__(self, ns_level=None, highpass=None, delay_ms=None, lib_path=None, linear=None):
        super().__init__()
        # linear=1 (AEC3's linear filter output, no suppressor) crashes inside the distro's
        # libwebrtc-audio-processing-1 1.3 (the linear buffer is only allocated through
        # EchoCanceller3Factory, which that build does not export). Kept off.
        linear = 0
        ns_level = int(os.environ.get("ECHO_AEC_NS", "0") if ns_level is None else ns_level)
        highpass = int(os.environ.get("ECHO_AEC_HIGHPASS", "1") if highpass is None else highpass)
        # The reference leads the mic by ~2.5 ms (40 samples) at the FPGA; AEC3 estimates the
        # delay itself, this is only its starting hint.
        self.delay_ms = int(os.environ.get("ECHO_AEC_DELAY_MS", "3") if delay_ms is None else delay_ms)
        lib_path = lib_path or os.environ.get("ECHO_AEC3_LIB", os.path.join(HERE, "aec3", "libaec3shim.so"))
        lib = ctypes.CDLL(lib_path)
        lib.aec3_new.restype = ctypes.c_void_p
        lib.aec3_new.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lib.aec3_process.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]
        lib.aec3_process.restype = ctypes.c_int
        lib.aec3_free.argtypes = [ctypes.c_void_p]
        self.lib = lib
        self.h = lib.aec3_new(ns_level, highpass, self.delay_ms, linear)
        if not self.h:
            raise RuntimeError("aec3_new failed")
        self._out = ctypes.create_string_buffer(FRAME * 2)

    def _frame(self, mic, ref):
        r = self.lib.aec3_process(self.h, mic, ref, self._out, self.delay_ms)
        return self._out.raw if r == 0 else mic

    def close(self):
        if self.h:
            self.lib.aec3_free(self.h)
            self.h = None


class EchoCanceller:
    @staticmethod
    def create(backend=None, **kw):
        backend = (backend or os.environ.get("ECHO_AEC", "aec3")).lower()
        if backend in ("0", "off", "none", "false", "no"):
            return Passthrough()
        if backend == "aec3":
            try:
                return Aec3(**kw)
            except OSError:
                backend = "speex"      # shim not built: fall back
        if backend == "speex":
            return SpeexAec(**kw)
        if backend == "speexraw":          # MDF only, no residual echo suppressor
            a = SpeexAec(**kw)
            a.name = "speexraw"
            a._frame = lambda m, r: (a.lib.speex_echo_cancellation(a.st, m, r, a._out), a._out.raw)[1]
            return a
        raise ValueError(f"unknown ECHO_AEC backend {backend!r}")
