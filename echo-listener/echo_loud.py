"""TV loudness guard (opt-in): "keep the TV volume steady". The Echo hears how loud the room is each second. When the
level jumps well above the recent normal and stays there for two seconds (a loud commercial, an explosion), the TV's
volume goes down two steps; as the level falls back below normal it goes up again, one step at a time, never above where
the guard found it. It switches itself off after GUARD_HOURS or when the TV is off. ECHO_LOUD=off turns the voice
commands off. The level is a plain loudness number: no audio is kept.
"""
import os
import re

JUMP = 2.2           # one second this many times the recent normal counts as loud
LOUD_SECONDS = 2     # ... this many in a row
STEP = 2             # volume presses per cut
MAX_CUT = 4          # never more than this many presses below where it started
COOLDOWN_S = 8
ACCEPT_S = 20        # loud this long without the cut helping: it is the new normal (someone turned it up, a loud scene)
RESTORE_BELOW = 0.75
RESTORE_SECONDS = 4
GUARD_HOURS = 3
MIN_LEVEL = 3.0      # x the room's noise floor: below this the TV is not audible, so nothing is learned from it

_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you )?"
_ON = re.compile(_P + r"(?:(?:turn on|start|enable|activate|use|switch on) (?:the )?(?:tv )?(?:loudness|volume) guard"
                 r"|guard (?:the )?(?:tv )?volume|(?:keep|hold|make) (?:the )?(?:tv )?volume (?:steady|even|level)"
                 r"|(?:turn down|lower|cut|quiet) (?:the )?(?:loud )?(?:commercials|ads)(?: automatically| for me)?"
                 r"|steady (?:the )?(?:tv )?volume)[.?!]*$", re.I)
_OFF = re.compile(_P + r"(?:(?:turn off|stop|disable|end|cancel|switch off) (?:the )?(?:tv )?(?:loudness|volume) guard"
                  r"|stop guarding (?:the )?(?:tv )?volume|stop (?:keeping|holding) (?:the )?(?:tv )?volume (?:steady|even|level))[.?!]*$", re.I)


def enabled():
    return os.environ.get("ECHO_LOUD", "on").lower() not in ("off", "0", "false", "no")


def match(text):
    t = " ".join((text or "").split())
    if _OFF.match(t):
        return "off", {}
    if _ON.match(t):
        return "on", {}
    return None, None


class Guard:
    def __init__(self, press, tv_on, floor=lambda: 60.0, clock=None, log=lambda m: None):
        """press(delta): volume keys on the TV (+n up, -n down), must not block. tv_on(): is the TV on (cheap)."""
        import time
        self.press, self.tv_on, self.floor, self.log = press, tv_on, floor, log
        self.clock = clock or time.monotonic
        self.on = False
        self._acc, self._n = 0.0, 0

    def start(self):
        self.on, self.until = True, self.clock() + GUARD_HOURS * 3600
        self._reset()
        return "Okay. I will keep the TV volume steady. Say stop guarding the volume to end it."

    def stop(self):
        self.on = False
        return "Okay. The volume guard is off."

    def handle(self, intent):
        return self.start() if intent == "on" else self.stop()

    def _reset(self):
        self.base, self.cut, self.loud, self.loud_total, self.calm, self.last_act = None, 0, 0, 0, 0, -1e9
        self._acc, self._n = 0.0, 0

    def feed(self, chunk_rms, chunk_s=0.08):
        """One mic chunk's loudness (called from the listener's pump: cheap). Every second one summary is judged."""
        if not self.on:
            return
        self._acc += chunk_rms * chunk_rms
        self._n += 1
        if self._n * chunk_s >= 1.0:
            level = (self._acc / self._n) ** 0.5
            self._acc, self._n = 0.0, 0
            self.second(level)

    def second(self, level):
        now = self.clock()
        if now > self.until or not self.tv_on():
            self.on = False
            self.log("loud guard: off (time is up or the TV is off)")
            return
        if level < MIN_LEVEL * max(self.floor(), 1.0):
            self.loud = self.loud_total = 0
            return
        if self.base is None:
            self.base = level
            return
        ratio = level / self.base
        if ratio >= JUMP:
            self.loud += 1
            self.loud_total += 1
            self.calm = 0
            if self.loud_total >= ACCEPT_S:
                self.log("loud guard: new normal level")
                self.base, self.cut, self.loud, self.loud_total = level, 0, 0, 0
            elif self.loud >= LOUD_SECONDS and now - self.last_act >= COOLDOWN_S and self.cut < MAX_CUT:
                self.cut += STEP
                self.last_act, self.loud = now, 0
                self.log(f"loud guard: level x{ratio:.1f}, volume down {STEP} (total {self.cut})")
                self.press(-STEP)
            return
        self.loud = self.loud_total = 0
        if self.cut and ratio < RESTORE_BELOW:
            self.calm += 1
            if self.calm >= RESTORE_SECONDS and now - self.last_act >= COOLDOWN_S + 2:
                self.cut -= 1
                self.last_act, self.calm = now, 0
                self.log(f"loud guard: back to normal, volume up 1 (still {self.cut} down)")
                self.press(+1)
            return
        self.calm = 0
        if ratio < 1.6:
            self.base = 0.95 * self.base + 0.05 * level     # follows slow changes in the programme's level
