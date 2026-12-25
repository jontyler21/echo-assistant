"""Pause the living room TV while a voice command is being heard, then resume it.

Only the first TV. Only when something is really playing, and it is resumed only if this
module paused it and the same app is still in front and still paused. MEDIA_PAUSE / MEDIA_PLAY are one-way keys,
never the play/pause toggle. ECHO_TV_HUSH=off turns it off.
"""
import os
import re
import subprocess
import threading

SERIAL = os.environ.get("ECHO_TV_ADB", "192.0.2.31:5555")
PLAY, PAUSE = "126", "127"                       # KEYCODE_MEDIA_PLAY, KEYCODE_MEDIA_PAUSE
KEEP_PAUSED = re.compile(r"^\W*(?:pause|stop|hold on|shush|quiet|be quiet)(?: it| that| please)?\W*$", re.I)
_STATE = re.compile(r"state=PlaybackState \{state=(?:[A-Z_]+\()?(\d+)")


def enabled():
    return os.environ.get("ECHO_TV_HUSH", "on").lower() not in ("off", "0", "false", "no")


def sessions(dump):
    """{package: playback state number} from `dumpsys media_session`."""
    out = {}
    for block in dump.split("package=")[1:]:
        m = _STATE.search(block)
        if m and out.get(block.split()[0]) != 3:      # an app with several sessions counts as playing if one is
            out[block.split()[0]] = int(m.group(1))
    return out


class TVHush:
    def __init__(self, serial=SERIAL, run=subprocess.run, log=lambda m: None):
        self.serial, self.run, self.log = serial, run, log
        self.paused = None            # package we paused
        self.keep = False             # a command whose reply was cut asked to stop: do not resume
        self.lock = threading.Lock()
        self._wake = None

    def _shell(self, *args):
        r = self.run(["adb", "-s", self.serial, "shell", *args], capture_output=True, timeout=5)
        return r.stdout.decode("utf-8", "replace")

    def on_wake(self):
        if not enabled():
            return None
        self._wake = threading.Thread(target=self.wake_sync, name="tv-hush-wake", daemon=True)
        self._wake.start()
        return self._wake

    def on_hold(self, heard=None):
        """Instead of on_done, when the reply was cut and the next command starts at once: the next on_done resumes."""
        self.keep = self.keep or bool(heard and KEEP_PAUSED.match(heard))

    def on_done(self, heard=None):
        t = threading.Thread(target=self.done_sync, args=(heard,), name="tv-hush-done", daemon=True)
        t.start()
        return t

    def _settle(self):
        t = self._wake
        if t is not None and t is not threading.current_thread():
            t.join(12)

    def wake_sync(self):
        with self.lock:
            if self.paused:
                return
            try:
                playing = [p for p, s in sessions(self._shell("dumpsys", "media_session")).items() if s == 3]
                if playing:
                    self._shell("input", "keyevent", PAUSE)
                    self.paused = playing[0]
                    self.log(f"tv hush: paused {self.paused}")
            except (OSError, subprocess.SubprocessError) as e:
                self.log(f"tv hush: {type(e).__name__}")

    def _resume(self):
        pkg, self.paused = self.paused, None
        if not pkg:
            return
        try:
            state = sessions(self._shell("dumpsys", "media_session")).get(pkg)
            focus = self._shell("dumpsys", "window", "|", "grep", "mCurrentFocus")
            if state == 2 and pkg + "/" in focus:
                self._shell("input", "keyevent", PLAY)
                self.log(f"tv hush: resumed {pkg}")
            else:
                self.log("tv hush: left alone (someone changed the TV)")
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"tv hush: {type(e).__name__}")

    def done_sync(self, heard=None):
        self._settle()
        with self.lock:
            keep, self.keep = self.keep or bool(heard and KEEP_PAUSED.match(heard)), False
            if keep:
                self.paused = None
            self._resume()

    def tv_command(self, text, intent, args, entity):
        """Call before a TV command runs. Returns a reply when the command is already done (so the caller
        must not send its key), else None."""
        if entity not in args.get("targets", []):
            return None
        self._settle()
        with self.lock:
            if not self.paused:
                return None
            key = args.get("key")
            if key in ("VOLUME_UP", "VOLUME_DOWN", "MUTE"):
                return None                       # resume afterwards as usual
            if key == "MEDIA_PLAY_PAUSE":         # the toggle would undo what was asked
                if re.search(r"\b(?:resume|unpause)\b", text or "", re.I):
                    self._resume()
                    return "Resumed."
                self.paused = None
                return "Paused."
            self.paused = None                    # open, search, home, power: do not resume the old video
            return None
