"""Barge-in helpers: interrupt Jarvis while it is speaking. The listener keeps listening for the wake word during its own
replies (the mic audio is already cleaned of the Echo's own playback by the echo canceller), checks a detection with the
same speech-to-text gate as a normal wake, then cuts the reply and starts a listening session. A tap on the screen
interrupts the same way. ECHO_BARGE=off turns the voice part off (a tap still interrupts).
"""
import io
import os
import wave

QUEUE_CHUNKS = 40     # about 3 s of audio kept for the gate while a reply plays


def enabled():
    return os.environ.get("ECHO_BARGE", "on").lower() not in ("off", "0", "false", "no")


def silence_wav(seconds=0.1, rate=16000):
    """A short silent WAV: publishing it makes WallPanel stop whatever it is playing at once."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


def ready(now, mute_until, intercom_muted, in_capture, on=True):
    """Should the barge-in listener be running: the Echo is speaking (its own mute window), no intercom clip, no command heard."""
    return bool(on and now < mute_until and not intercom_muted and not in_capture)
