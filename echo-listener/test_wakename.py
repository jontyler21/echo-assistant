"""The name the assistant answers to (echo_wakename.py): what the speech model writes for "Nocti" becomes the name every rule knows, ordinary
words stay as they are, and with "Hey Jarvis" nothing changes. Offline. Run: python3 -I test_wakename.py"""
import json
import os
import subprocess
import sys
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_wakename as N  # noqa: E402

NOCTI = N.WakeName(("okay_nocti", "nocti"))
JARVIS = N.WakeName(("hey_jarvis",))


class Names(unittest.TestCase):
    def test_the_setting(self):
        self.assertEqual(N.parse(None), ("hey_jarvis",))
        self.assertEqual(N.parse(""), ("hey_jarvis",))
        self.assertEqual(N.parse("okay_nocti"), ("okay_nocti",))
        self.assertEqual(N.parse(" okay_nocti, nocti ,nocti"), ("okay_nocti", "nocti"))

    def test_unknown_or_mixed_names_are_refused(self):
        for bad in ("nocti2", "hey_jarvis,nocti"):
            with self.assertRaises(ValueError, msg=bad):
                N.parse(bad)

    def test_the_name_it_calls_itself(self):
        self.assertEqual((JARVIS.name, NOCTI.name), ("Jarvis", "Nocti"))
        self.assertEqual(NOCTI.call("You are Jarvis, a voice assistant."), "You are Nocti, a voice assistant.")
        self.assertEqual(JARVIS.call("You are Jarvis, a voice assistant."), "You are Jarvis, a voice assistant.")


class Heard(unittest.TestCase):
    def test_jarvis_changes_nothing(self):
        for t in ("Hey Jarvis, pause.", "Okay Nocti, pause.", "okay naughty", "", None):
            self.assertEqual(JARVIS.heard(t), t)
            self.assertEqual(JARVIS.at_wake(t), t)
            self.assertEqual(JARVIS.shown(t), t)

    def test_the_name_and_its_spellings(self):
        for t, want in (("Okay Nocti, what time is it?", "Hey Jarvis, what time is it?"), ("Nocti. Pause.", "Jarvis. Pause."), ("OK, Nakti, stop", "Hey Jarvis, stop"),
                        ("good night Nocti", "good night Jarvis"), ("Noctier, stop", "Jarvis, stop"), ("Nogti", "Jarvis"), ("O.K. Nocti pause", "Hey Jarvis pause"), ("hey nocti", "Hey Jarvis")):
            self.assertEqual(NOCTI.heard(t), want, t)

    def test_ordinary_words_stay(self):
        for t in ("I didn't notice", "that was naughty", "two weeks notice", "Okay, naughty dog.", "okay not the kitchen", "octopus", "noctilucent clouds", "nocturnal animals", "a nifty idea", "naptime", "", None):
            self.assertEqual(NOCTI.heard(t), t)

    def test_at_the_wake_words_that_sound_like_it_count_too(self):
        for t, want in (("Okay, naughty.", "Hey Jarvis."), ("ok naughty, pause", "Hey Jarvis, pause"), ("Okay, not tea. Stop.", "Hey Jarvis. Stop."), ("Okenati, stop", "Hey Jarvis, stop"),
                        ("Okay, nothing", "Hey Jarvis"), ("Naughty.", "Jarvis."), ("Not tea, pause", "Jarvis, pause"), ("Not to turn it down", "Jarvis turn it down"), ("O Ginapti", "Hey Jarvis"), ("Okay Nocti, not the kitchen", "Hey Jarvis, not the kitchen")):
            self.assertEqual(NOCTI.at_wake(t), want, t)
        for t in ("that was naughty", "please notice", "Notice.", "service", "it is not the kitchen", "okay then", "Nothing.", "Okinawa", "Kennedy", "no", "No."):
            self.assertEqual(NOCTI.at_wake(t), t)

    def test_each_model_brings_only_its_own_words(self):
        okay, alone = N.WakeName(("okay_nocti",)), N.WakeName(("nocti",))
        self.assertEqual((okay.at_wake("Naughty."), alone.at_wake("Naughty.")), ("Naughty.", "Jarvis."))
        self.assertEqual((okay.at_wake("Okay, naughty."), alone.at_wake("Okay, nothing.")), ("Hey Jarvis.", "Hey Jarvis."))
        self.assertEqual((okay.at_wake("Listen, naughty."), alone.at_wake("Listen, naughty.")), ("Listen, naughty.", "Hey Jarvis."))

    def test_whatever_is_said_in_front_of_the_name(self):
        for t, want in (("Listen, Nocti, pause", "Hey Jarvis, pause"), ("Hey there Nocti", "Hey Jarvis"), ("Hello Nocti, stop", "Hey Jarvis, stop"), ("Alright Nakti", "Hey Jarvis"),
                        ("Good morning, Nocti. What's the weather?", "Good morning, Jarvis. What's the weather?"), ("Excuse me, Nocti", "Hey Jarvis")):
            self.assertEqual(NOCTI.heard(t), want, t)
        for t, want in (("Hello, naughty.", "Hey Jarvis."), ("Wake up, not tea. Stop.", "Hey Jarvis. Stop."), ("Good morning, naughty.", "good morning Jarvis."), ("Yonakti", "Hey Jarvis"),
                        ("Alright, knocked it", "Hey Jarvis")):
            self.assertEqual(NOCTI.at_wake(t).lower(), want.lower(), t)
            self.assertEqual(NOCTI.heard(t), t)
        for t in ("Oh no, not that", "Hello nobody", "Listen to me", "please notice", "I said hi, not him"):
            self.assertEqual(NOCTI.at_wake(t), t)

    def test_what_the_screen_shows(self):
        self.assertEqual(NOCTI.shown("Hey Jarvis, pause"), "Nocti, pause")
        self.assertEqual(NOCTI.shown("good night Jarvis"), "good night Nocti")
        self.assertIsNone(NOCTI.shown(None))
        self.assertEqual(N.WakeName(("okay_nocti",)).shown("Hey Jarvis, pause"), "Okay Nocti, pause")


CHILD = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
import echo_wakegate as G, echo_listener as L, echo_followup as F, echo_brain as B, echo_local_tier as T, voice_commands as V
class A: once = True; inject = None; show = False; wake = None
said = "Okay Nocti, cancel all timers."
print(json.dumps({
    "gate": [G.matches(t) for t in ("Okay Nocti.", "Nocti", "okay naughty", "service", "hey travis", "that was naughty", "two weeks notice", "")],
    "after": [G.after(t) for t in (said, "Ok, naughty, pause", "at your service. Nocti, stop", "Nocti.", "that was naughty")],
    "clean": L.stt_clean(said), "window": L.window_words(L.stt_clean("Okay Nocti. Yes.")), "name_only": bool(F._NAME_ONLY.match(L.stt_clean("Okay, Nocti."))),
    "names": L.wake_names(), "prompts": [("Nocti" in p, "Jarvis" in p) for p in (B.SYSTEM, B.WEB_SYSTEM, B.WORD_SYSTEM, T.SYSTEM, T.SYSTEM_OFFLINE)]}))
"""


class WholeListener(unittest.TestCase):
    """The modules read the name when they start, so a second Python starts them with the new one."""

    def run_with(self, names):
        env = dict(os.environ, ECHO_WAKE_NAMES=names)
        p = subprocess.run([sys.executable, "-c", CHILD, HERE], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        return json.loads(p.stdout.splitlines()[-1])

    def test_nocti(self):
        got = self.run_with("nocti")
        self.assertEqual(got["gate"], [True, True, True, False, False, False, False, False])
        self.assertEqual(got["after"], ["cancel all timers.", "pause", "stop", "Jarvis.", None])
        self.assertEqual((got["clean"], got["window"], got["name_only"]), ("Hey Jarvis, cancel all timers.", "", True))
        self.assertEqual(got["names"], ["nocti"])
        self.assertEqual(got["prompts"], [[True, False]] * 5)

    def test_jarvis(self):
        got = self.run_with("")
        self.assertEqual(got["gate"], [False, False, False, True, True, False, False, False])
        self.assertEqual((got["names"], got["clean"]), (["hey_jarvis"], "Okay Nocti, cancel all timers."))
        self.assertEqual(got["prompts"], [[False, True]] * 5)


if __name__ == "__main__":
    unittest.main()
