"""Offline tests for the follow-up window (S6, 2026-11-25): echo_followup.py and its hooks in echo_listener.py.
No Echo, no microphone, no audio: chunks are synthetic sine levels, Whisper is a stub, handle() is a stub that
records what it got, the music check is a stub. The real Listener.capture() runs (endpointing, thresholds).
Run: python3 -I test_followup.py"""
import array
import asyncio
import importlib
import math
import os
import sys
import tempfile
import time
import unittest

os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
for k in ("ECHO_TAP", "ECHO_FOLLOWUP", "ECHO_FOLLOWUP_S", "ECHO_REPLY_CAPTION"):
    os.environ.pop(k, None)
TMP = tempfile.mkdtemp(prefix="fu-test-")
os.environ["ECHO_FOLLOWUP_STATE"] = os.path.join(TMP, "followup.json")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import echo_followup as F  # noqa: E402

QUIET, LOUD = 100, 3000


def chunk(level):
    a = array.array("h", (int(level * math.sqrt(2) * math.sin(2 * math.pi * 440 * i / L.RATE))
                          for i in range(L.CHUNK)))
    return a.tobytes()


class FakeStream:
    final = "and how long do I bake it"

    def __init__(self):
        self.sent, self.buf = 0, []

    async def open(self):
        pass

    async def send(self, c):
        self.sent += len(c)
        self.buf.append(c)

    async def finish(self):
        return FakeStream.final

    def close(self):
        pass


class Duck:
    def __init__(self, paused=None, api_paused=None):
        self.paused, self.api_paused, self._wake_thread = paused, api_paused, None


def listener(seconds=0.8, music=None):
    lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
    states = []
    lis.vs.set = lambda state, **kw: (states.append((state, kw)), setattr(lis.vs, "state", state))
    lis.vs.level = lambda *a, **k: None
    lis.states = states
    lis.floor.extend([QUIET] * 40)
    if os.path.exists(F.STATE_PATH):
        os.remove(F.STATE_PATH)
    fu = lis.followup()
    fu.seconds = seconds
    fu.music_playing = music
    lis.handled = []
    lis.acks = []
    lis.publish_ack = lambda: lis.acks.append(1)
    lis.chime_url = "http://x/chime.wav"

    async def handle(text):          # a stub turn: a Claude answer for questions, else a device command
        lis.handled.append(text)
        lis.lat["route"] = "command" if "?" in text or text.startswith("and") else "other"
        lis.say_gen += 1
        lis.last_said = "About twenty minutes." if lis.lat["route"] == "command" else "Done."
    lis.handle = handle
    return lis


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (L.WhisperStream, L.transcribe, L.media_duck.default, L.log, F.GUARD_S)
        L.WhisperStream = FakeStream
        L.media_duck.default = lambda *a, **k: Duck()
        F.GUARD_S = 0.0
        FakeStream.final = "and how long do I bake it"
        self.logs = []
        L.log = self.logs.append

        async def transcribe(pcm):
            return FakeStream.final
        L.transcribe = transcribe

    def tearDown(self):
        L.WhisperStream, L.transcribe, L.media_duck.default, L.log, F.GUARD_S = self.saved

    def run_after(self, lis, levels, route="command", reply="Paris is the capital of France.", error=False,
                  answer=None, duck=None, heard="Claude, what is the capital of France", tap_at=None, tail=60):
        """One handled turn (route/reply as given), then after_turn() with `levels` fed into the mic queue."""
        async def go():
            q = asyncio.Queue()
            gen0, err0 = lis.say_gen, getattr(lis.vs, "err_n", 0)
            lis.lat = {"route": route}
            if answer:
                lis.lat["answer"] = answer
            if error:
                lis.vs.set("error", hint="Claude bridge did not answer")
            if reply:
                lis.say_gen += 1
                lis.last_said = reply

            async def feed():
                for i, v in enumerate(list(levels) + [QUIET] * tail):
                    await q.put((time.monotonic(), chunk(v)))
                    if tap_at is not None and i == tap_at:
                        self.assertTrue(lis.on_tap())
                    await asyncio.sleep(0.004)
            f = asyncio.ensure_future(feed())
            t0 = time.monotonic()
            last = await asyncio.wait_for(F.after_turn(lis, q, heard, gen0, err0, duck or Duck(), self.logs.append), 10)
            f.cancel()
            return last, time.monotonic() - t0
        return asyncio.run(go())


class Decide(unittest.TestCase):
    def fu(self, **kw):
        return F.FollowUp(enabled=True, seconds=6, path=os.path.join(TMP, "d.json"), log=lambda *a: None, **kw)

    def test_claude_answer_opens(self):
        self.assertEqual(self.fu().decide("Claude, why is the sky blue", "command", "Because...", False),
                         (True, "claude answer"))

    def test_model_answer_opens(self):
        self.assertTrue(self.fu().decide("what's a good name for a cat", "other", "Maybe Miso.", False, "local")[0])

    def test_cooking_question_opens_but_steps_do_not(self):
        fu = self.fu()
        self.assertTrue(fu.decide("can I use margarine", "cook:cook.ask", "Yes, margarine works.", False)[0])
        self.assertFalse(fu.decide("next", "cook:cook.next", "Step 3. Stir the sauce.", False)[0])

    def test_reply_question_opens_device_command_does_not(self):
        fu = self.fu()
        self.assertEqual(fu.decide("play something", "music", "Did you mean the podcast?", False)[1],
                         "reply asks a question")
        self.assertEqual(fu.decide("turn on the kitchen lights", "other", "Turned on the lights.", False),
                         (False, "command"))
        self.assertFalse(fu.decide("how long left", "timer:timer.left", "Is that the pasta timer?", False)[0])

    def test_never_after_error_or_cancel(self):
        fu = self.fu()
        self.assertEqual(fu.decide("Claude, hi", "command", "Sorry, the Claude bridge did not answer.", True),
                         (False, "error"))
        for w in ("stop", "Cancel.", "never mind", "Okay, thanks.", "That's all, Jarvis", "thank you"):
            self.assertEqual(fu.decide(w, "command", "Okay.", False), (False, "closer"), w)
        self.assertEqual(fu.decide("Claude, hi", "command", "", False), (False, "no reply"))

    def test_kill_switches(self):
        self.assertEqual(F.FollowUp(enabled=False, path=os.path.join(TMP, "k.json")).decide("q", "command", "a", False),
                         (False, "off"))
        self.assertFalse(F.FollowUp(enabled=True, seconds=0, path=os.path.join(TMP, "k.json")).active())
        for env, want in (({"ECHO_FOLLOWUP": "off"}, False), ({"ECHO_FOLLOWUP_S": "0"}, False), ({}, True)):
            saved = dict(os.environ)
            try:
                os.environ.pop("ECHO_FOLLOWUP", None)
                os.environ.pop("ECHO_FOLLOWUP_S", None)
                os.environ.update(env)
                m = importlib.reload(F)
                self.assertEqual(m.ENABLED and m.SECONDS > 0, want, env)
            finally:
                os.environ.clear()
                os.environ.update(saved)
                importlib.reload(F)
        self.assertEqual(F.SECONDS, 6.0)

    def test_voice_opt_out_persists(self):
        p = os.path.join(TMP, "v.json")
        fu = F.FollowUp(enabled=True, seconds=6, path=p, log=lambda *a: None)
        self.assertIsNone(fu.voice_toggle("what's the weather"))
        self.assertIn("no more", fu.voice_toggle("Stop listening for follow-ups."))
        self.assertFalse(fu.active())
        self.assertFalse(F.FollowUp(enabled=True, seconds=6, path=p).active())   # kept across a restart
        self.assertIn("listen", fu.voice_toggle("listen for follow ups again"))
        self.assertTrue(F.FollowUp(enabled=True, seconds=6, path=p).active())
        self.assertIsNotNone(fu.voice_toggle("turn off followups"))
        self.assertFalse(fu.active())

    def test_noise_phrases(self):
        for t in ("Thank you.", "you", "Thanks for watching!", "...", ""):
            self.assertTrue(F.is_noise(t) or F.is_closer(t), t)
        self.assertFalse(F.is_noise("how long do I bake it"))

    def test_music(self):
        fu = self.fu(music_playing=lambda: True)
        self.assertEqual(fu.music_ok(Duck(paused={"t": 1}), "command"), (True, "music paused by the wake word"))
        self.assertEqual(fu.music_ok(Duck(api_paused=5.0), "command")[0], True)
        self.assertEqual(fu.music_ok(Duck(), "music")[0], False)
        self.assertEqual(fu.music_ok(Duck(), "command")[0], None)     # ask spotify


class Window(Base):
    def test_silence_closes_quietly(self):
        lis = listener()
        last, took = self.run_after(lis, [QUIET] * 5, tail=400)
        self.assertEqual(lis.handled, [])
        self.assertTrue(any("FOLLOW-UP: window 1 open" in m for m in self.logs))
        self.assertTrue(any("closed quietly" in m for m in self.logs))
        self.assertNotIn("error", [s for s, _ in lis.states])        # no "No command heard"
        self.assertEqual(lis.states[-1], ("listening", {"hint": F.HINT}))
        self.assertFalse(lis.in_capture or lis.in_followup)
        self.assertFalse(hasattr(lis, "start_mult") and "start_mult" in lis.__dict__)
        self.assertLess(took, 3)
        self.assertEqual(lis.acks, [])                                 # never the ack chime

    def test_speech_is_handled_like_a_command(self):
        lis = listener()
        last, _ = self.run_after(lis, [QUIET] * 3 + [LOUD] * 12 + [QUIET] * 30, tail=400)
        self.assertEqual(lis.handled[0], "and how long do I bake it")
        self.assertEqual(last, "and how long do I bake it")
        self.assertEqual(lis.acks, [])

    def say_in_turn(self, *texts):
        """Each captured stretch of speech is transcribed as the next of these."""
        left = list(texts)

        class Stream(FakeStream):
            def __init__(self):
                super().__init__()
                self.text = left.pop(0) if left else ""

            async def finish(self):
                return self.text

        async def transcribe(pcm):
            raise RuntimeError("no speculative transcript in this test")
        L.WhisperStream, L.transcribe = Stream, transcribe

    def test_name_then_a_pause_then_the_command(self):
        """'Hey Jarvis' said again while the window is open, a pause, then the command: the command used to be lost."""
        for name in ("Hey Jarvis.", "Jarvis?", "Okay, Jarvis."):
            lis = listener()
            self.say_in_turn(name, "turn on the oven light")
            self.run_after(lis, [LOUD] * 8 + [QUIET] * 16 + [LOUD] * 12 + [QUIET] * 30, tail=400)
            self.assertEqual(lis.handled, ["turn on the oven light"], name)
            self.assertEqual(lis.acks, [])            # no "Yes?" over the command that is about to come

    def test_only_the_name_ends_quietly(self):
        lis = listener()
        self.say_in_turn("Hey Jarvis.")
        _, took = self.run_after(lis, [LOUD] * 8, tail=2000)
        self.assertEqual(lis.handled, [])
        self.assertNotIn("error", [s for s, _ in lis.states])
        self.assertFalse(lis.in_capture or lis.in_followup)
        self.assertLess(took, F.NAMED_S + 3)

    def test_other_short_words_do_not_keep_the_window_open(self):
        for heard in ("Yes.", "you", "Jarvis is a funny name", "Hey."):
            lis = listener()
            self.say_in_turn(heard, "the second half starts now")
            self.run_after(lis, [LOUD] * 8 + [QUIET] * 16 + [LOUD] * 12 + [QUIET] * 30, tail=400)
            self.assertNotIn("the second half starts now", lis.handled, heard)

    def test_the_name_over_and_over_does_not_hold_the_microphone(self):
        lis = listener()
        self.say_in_turn(*["Hey Jarvis."] * 50)
        self.run_after(lis, ([LOUD] * 8 + [QUIET] * 16) * 12, tail=400)
        self.assertEqual(lis.handled, [])
        self.assertLessEqual(sum("only my name" in m for m in self.logs), F.NAMED_TRIES)

    def test_tap_after_the_name(self):
        lis = listener()
        self.say_in_turn("Hey Jarvis.")
        old, L.TAP_START_WAIT = L.TAP_START_WAIT, 0.5
        try:
            self.run_after(lis, [LOUD] * 8 + [QUIET] * 40, tap_at=40, tail=2000)
        finally:
            L.TAP_START_WAIT = old
        self.assertEqual(lis.acks, [1])              # today's tap session, with its "Yes?"
        self.assertFalse(lis.in_capture or lis.in_followup)

    def test_a_timer_that_is_due_ends_it(self):
        lis = listener()
        self.say_in_turn("Hey Jarvis.", "turn on the oven light")
        old, F._alert_in = F._alert_in, lambda lis: 0.2
        try:
            self.run_after(lis, [LOUD] * 8 + [QUIET] * 16 + [LOUD] * 12 + [QUIET] * 30, tail=400)
        finally:
            F._alert_in = old
        self.assertEqual(lis.handled, [])

    def test_the_reply_in_a_window_can_be_interrupted(self):
        """in_capture stayed on while a follow-up was answered: the wake word and a tap were ignored until the reply ended."""
        for tap_at in (None, 0):              # words said in the window; a tap in the window, then words
            lis = listener()
            seen, handle = [], lis.handle

            async def answer(text):
                lis.mute_until = time.monotonic() + 0.3            # the Echo speaks
                seen.append(L.echo_barge.ready(time.monotonic(), lis.mute_until, False, lis.in_capture))
                await handle(text)
            lis.handle = answer
            FakeStream.final = "turn on the oven light"
            self.run_after(lis, [QUIET] * 8 + [LOUD] * 12 + [QUIET] * 30, tap_at=tap_at, tail=400)
            self.assertEqual((lis.handled, seen), (["turn on the oven light"], [True]), tap_at)

    def test_chain_stops_after_a_command_reply(self):
        lis = listener()
        FakeStream.final = "turn on the oven light"
        self.run_after(lis, [LOUD] * 12 + [QUIET] * 30, tail=400)
        self.assertEqual(lis.handled, ["turn on the oven light"])     # the stub answers "Done.": no 2nd window
        self.assertTrue(any("not opened (command)" in m for m in self.logs))

    def test_tv_noise_below_onset_is_ignored(self):
        lis = listener()
        tv = [int(QUIET * 3.0)] * 40         # above the wake/tap start (2.5x floor), below the window's 3.5x
        last, _ = self.run_after(lis, tv, tail=400)
        self.assertEqual(lis.handled, [])
        self.assertTrue(any("nothing said" in m for m in self.logs))

    def test_short_blips_do_not_start(self):
        lis = listener()
        blips = ([LOUD] * 2 + [QUIET] * 6) * 6   # 2 loud chunks (0.16 s) at a time: a clap, a pan
        self.run_after(lis, blips, tail=400)
        self.assertEqual(lis.handled, [])

    def test_whisper_noise_closes_quietly(self):
        lis = listener()
        FakeStream.final = "Thank you."
        self.run_after(lis, [LOUD] * 12 + [QUIET] * 30, tail=400)
        self.assertEqual(lis.handled, [])
        self.assertTrue(any("closed quietly" in m for m in self.logs))

    def test_no_window_after_error(self):
        lis = listener()
        self.run_after(lis, [LOUD] * 12, error=True, reply="Sorry, the Claude bridge did not answer.")
        self.assertEqual(lis.handled, [])
        self.assertTrue(any("not opened (error)" in m for m in self.logs))

    def test_no_window_after_cancel_or_device_command(self):
        lis = listener()
        self.run_after(lis, [LOUD] * 12, heard="cancel", reply="Okay.", route="other")
        self.run_after(lis, [LOUD] * 12, heard="turn off the lights", reply="Turned off the lights.", route="other")
        self.assertEqual(lis.handled, [])
        self.assertTrue(any("not opened (closer)" in m for m in self.logs))
        self.assertTrue(any("not opened (command)" in m for m in self.logs))

    def test_music_playing_blocks_unless_ducked(self):
        lis = listener(music=lambda: True)
        self.run_after(lis, [LOUD] * 12)
        self.assertTrue(any("not opened (music playing)" in m for m in self.logs))
        self.assertEqual(lis.handled, [])
        self.logs.clear()
        self.run_after(lis, [LOUD] * 12 + [QUIET] * 30, duck=Duck(paused={"t": 0}), tail=400)
        self.assertEqual(lis.handled, ["and how long do I bake it"])

    def test_music_check_failure_is_safe(self):
        def boom():
            raise RuntimeError("no spotify")
        lis = listener(music=boom)
        self.run_after(lis, [LOUD] * 12)
        self.assertEqual(lis.handled, [])

    def test_voice_off_and_kill_switch(self):
        lis = listener()
        lis.fu.voice_toggle("stop listening for follow-ups")
        self.run_after(lis, [LOUD] * 12)
        self.assertEqual(lis.handled, [])
        self.assertFalse(any("FOLLOW-UP" in m for m in self.logs))
        lis.fu.voice_off = False
        lis.fu.enabled = False
        self.run_after(lis, [LOUD] * 12)
        self.assertEqual(lis.handled, [])

    def test_tap_during_window_starts_a_tap_session(self):
        lis = listener()
        lis.start_wait = 0
        levels = [QUIET] * 4 + [QUIET] * 3 + [LOUD] * 12 + [QUIET] * 30
        last, _ = self.run_after(lis, levels, tap_at=3, tail=400)
        self.assertTrue(any("tap on Talk" in m for m in self.logs))
        self.assertEqual(lis.acks, [1])                    # a tap session plays the ack, as today
        self.assertTrue(lis.via_tap)
        self.assertEqual(lis.handled[0], "and how long do I bake it")

    def test_tap_ignored_in_normal_capture_but_not_in_window(self):
        lis = listener()
        lis.in_capture = True
        self.assertFalse(lis.on_tap())
        lis.in_followup = True
        self.assertTrue(lis.on_tap())

    def test_chain_limit(self):
        lis = listener()
        speech = [LOUD] * 12 + [QUIET] * 30
        self.run_after(lis, speech * (F.MAX_CHAIN + 2), tail=400)
        self.assertEqual(len(lis.handled), F.MAX_CHAIN)
        self.assertTrue(any("chain limit" in m for m in self.logs))

    def test_wake_thresholds_unchanged_outside_window(self):
        lis = listener()
        self.assertNotIn("start_mult", lis.__dict__)
        self.assertNotIn("start_run", lis.__dict__)


class Conversation(Base):
    """ECHO_CONVERSATION=on: the window opens after every handled command, not only after answers."""

    def talk(self, **kw):
        lis = listener(**kw)
        lis.fu.talk = True
        lis.timers = lis.reminders = lis.tv_hush = None
        return lis

    def fu(self):
        return F.FollowUp(enabled=True, seconds=6, path=os.path.join(TMP, "t.json"), log=lambda *a: None, talk=True)

    def test_off_by_default(self):
        self.assertFalse(F.TALK)
        self.assertFalse(F.FollowUp(path=os.path.join(TMP, "t.json")).talk)

    def test_any_handled_command_opens(self):
        fu = self.fu()
        for heard, route, reply in (("what's the weather this week", "weather:general", "Sunny."),
                                    ("turn off the lights", "other", "Turned off the lights."),
                                    ("add milk", "list:list.add", "Added milk."),
                                    ("set a timer for ten minutes", "timer:timer.set", "Ten minutes."),
                                    ("go home", "home", ""), ("open Claude", "claude", "")):
            self.assertEqual(fu.decide(heard, route, reply, False), (True, "conversation"), heard)

    def test_what_still_ends_it(self):
        fu = self.fu()
        self.assertEqual(fu.decide("thanks", "other", "Sure.", False), (False, "closer"))
        self.assertEqual(fu.decide("turn on x", "other", "No.", True), (False, "error"))
        self.assertEqual(fu.decide("and he ran it in", "other:ignored", "", False), (False, "no reply"))
        self.assertEqual(fu.decide("first in the north", "other", "Sorry, I couldn't understand that", False,
                                   ha_code="no_intent_match"), (False, "not understood"))
        self.assertEqual(fu.decide("pause the TV", "tv:tv.pause", "Paused.", False), (False, "tv command"))
        self.assertEqual(fu.decide("what time is it", "other", "Noon.", False, held=True),
                         (False, "music or TV waits to resume"))

    def test_a_model_answer_still_opens_with_an_ha_code(self):
        self.assertTrue(self.fu().decide("name a cat", "other", "Miso.", False, "local", ha_code="no_intent_match")[0])

    def test_commands_chain_without_the_wake_word(self):
        lis = self.talk()
        FakeStream.final = "turn on the oven light"
        self.run_after(lis, ([LOUD] * 12 + [QUIET] * 30) * 2, route="weather:general", reply="Sunny.",
                       heard="what's the weather", tail=400)
        self.assertEqual(lis.handled, ["turn on the oven light"] * 2)
        self.assertEqual(lis.acks, [])

    def test_music_command_and_paused_music_or_tv_do_not_open(self):
        lis = self.talk()
        self.run_after(lis, [LOUD] * 12, route="music", reply="Playing Miles Davis.", heard="play miles davis")
        self.run_after(lis, [LOUD] * 12, route="other", reply="Noon.", heard="what time is it", duck=Duck(paused={"t": 1}))
        lis.tv_hush = type("H", (), {"paused": "com.netflix"})()
        self.run_after(lis, [LOUD] * 12, route="other", reply="Noon.", heard="what time is it")
        self.assertEqual(lis.handled, [])

    def test_window_closes_before_a_timer_rings(self):
        now = time.time()
        T = lambda **t: type("T", (), {"timers": [t], "clock": staticmethod(time.time), "ringing": lambda s: []})()  # noqa: E731
        lis = self.talk(seconds=5)
        lis.timers = T(state="running", end=now + 1.6)
        _, took = self.run_after(lis, [], route="other", reply="Noon.", heard="what time is it", tail=1500)
        self.assertTrue(any("FOLLOW-UP" in m for m in self.logs))
        self.assertLess(took, 2.5)
        self.logs.clear()
        lis.timers, lis.reminders = None, T(state="ringing", end=now - 5, next_alert=now - 1)
        self.run_after(lis, [LOUD] * 12, route="other", reply="Noon.", heard="what time is it")
        self.assertTrue(any("not opened (a timer or reminder is due)" in m for m in self.logs))
        self.assertEqual(lis.handled, [])


class Hooks(unittest.TestCase):
    def test_caption_is_short(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.caption = ""
        long = "word " * 60

        async def go():
            lis.tts = None   # say() fails after the caption is set; only the caption matters here
            try:
                await lis.say(long)
            except Exception:
                pass
        asyncio.run(go())
        self.assertLessEqual(len(lis.caption), 119)
        self.assertTrue(lis.caption.endswith("…"))

    def test_voice_toggle_routed_first(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs.set = lambda *a, **k: None
        said = []

        async def say(t, cache=True):
            said.append(t)
        lis.say = say
        p = F.STATE_PATH
        asyncio.run(lis.handle("stop listening for follow-ups"))
        self.assertTrue(said and "no more" in said[0])
        self.assertFalse(lis.followup().active())
        asyncio.run(lis.handle("listen for follow-ups"))
        self.assertTrue(lis.followup().active())
        if os.path.exists(p):
            os.remove(p)

    def test_error_counter(self):
        lis = L.Listener(type("A", (), {"once": True, "inject": None, "show": False, "wake": "hey_jarvis"})())
        lis.vs._put = lambda m: None
        lis.followup()
        lis.vs.set("error", hint="x")
        lis.vs.set("speaking")
        self.assertEqual(lis.vs.err_n, 1)
        self.assertEqual(lis.vs.state, "speaking")


if __name__ == "__main__":
    unittest.main(verbosity=1)
