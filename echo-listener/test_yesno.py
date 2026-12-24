"""Offline tests for spoken yes/no confirmations. The listener asks two yes/no questions:
cooking's "Stop cooking? Two timers are still running." and Spotify's "Did you mean A, or B?". After either,
a pending confirmation (ECHO_CONFIRM_S, default 15 s) opens the follow-up window, keeps "okay" / "nope" /
"never mind" from being dropped as closers, and maps the short answer to the asker's own "yes" / "no".
No Echo, no microphone, no audio. Run: python3 -I test_yesno.py"""
import asyncio
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_followup as TF  # noqa: E402  (env setup, fake mic and Whisper)
import test_cooking as TC   # noqa: E402  (cooking rig)

L, F = TF.L, TF.F
QUIET, LOUD = TF.QUIET, TF.LOUD
SPEECH = [QUIET] * 3 + [LOUD] * 12 + [QUIET] * 30


def run(coro):
    return asyncio.run(coro)


class Decide(unittest.TestCase):
    def fu(self):
        return F.FollowUp(enabled=True, seconds=6, path=os.path.join(TF.TMP, "yn.json"), log=lambda *a: None)

    def test_confirm_opens_even_without_a_question_mark_at_the_end(self):
        r = self.fu().decide("stop cooking", "cook:cook.stop", "Stop cooking? Two timers are still running.",
                             False, confirm=True)
        self.assertEqual(r, (True, "yes/no question"))

    def test_without_confirm_unchanged(self):
        r = self.fu().decide("stop cooking", "cook:cook.stop", "Stop cooking? Two timers are still running.", False)
        self.assertEqual(r, (False, "command"))

    def test_music_route_with_confirm_checks_the_music_instead_of_refusing(self):
        fu = self.fu()
        fu.music_playing = lambda: True
        self.assertEqual(fu.music_ok(TF.Duck(), "music")[0], False)
        self.assertEqual(fu.music_ok(TF.Duck(), "music", confirm=True)[0], None)


class Window(TF.Base):
    def turn(self, lis, kind, answer, route, reply):
        lis.confirm = (kind, time.monotonic() + 15)
        TF.FakeStream.final = answer
        return self.run_after(lis, SPEECH, route=route, reply=reply, heard="stop cooking", tail=400)

    def test_yes_after_stop_cooking_question_is_heard(self):
        lis = TF.listener()
        self.turn(lis, "cook", "yes", "cook:cook.stop", "Stop cooking? Two timers are still running.")
        self.assertEqual(lis.handled[0], "yes")
        self.assertTrue(any("yes/no question" in m for m in self.logs))

    def test_closer_words_are_answers_while_a_confirm_waits(self):
        for word in ("okay", "nope", "never mind", "no thanks", "cancel"):
            lis = TF.listener()
            self.turn(lis, "cook", word, "cook:cook.stop", "Stop cooking? Two timers are still running.")
            self.assertEqual(lis.handled[:1], [word], word)

    def test_spotify_question_opens_window_when_no_music(self):
        lis = TF.listener(music=lambda: False)
        self.turn(lis, "spotify", "yes", "music", "Did you mean Yesterday by the Beatles, or Yesterday by Leona Lewis?")
        self.assertEqual(lis.handled[:1], ["yes"])

    def test_no_pending_okay_still_closes_quietly(self):
        lis = TF.listener()
        TF.FakeStream.final = "okay"
        self.run_after(lis, SPEECH, tail=400)
        self.assertEqual(lis.handled, [])

    def test_expired_confirm_does_not_open(self):
        lis = TF.listener()
        lis.confirm = ("cook", time.monotonic() - 1)
        TF.FakeStream.final = "yes"
        self.run_after(lis, SPEECH, route="cook:cook.stop", reply="Stop cooking? Two timers are still running.",
                       heard="stop cooking", tail=400)
        self.assertEqual(lis.handled, [])
        self.assertIsNone(lis.pending_confirm())


class Wiring(TC.TestListenerWiring):
    """The real handle() with the cooking rig (TestListenerWiring.setUp builds it)."""
    test_next_is_spotify_when_not_cooking = test_next_is_the_next_step_while_cooking = None
    test_video_refused_while_cooking = test_timer_phrases_still_reach_the_timers = None

    def ask(self):
        self.g.start()
        run(self.lis.handle("set a rice timer for 15 minutes"))
        run(self.lis.handle("set a sauce timer for 2 minutes"))
        run(self.lis.handle("stop cooking"))
        self.assertEqual(self.said[-1], "Stop cooking? Two timers are still running.")
        self.assertEqual(self.lis.pending_confirm(), "cook")

    def test_go_ahead_confirms(self):
        self.ask()
        run(self.lis.handle("go ahead"))
        self.assertTrue(self.said[-1].startswith("Stopped cooking"), self.said[-1])
        self.assertIsNone(self.lis.pending_confirm())

    def test_stop_it_still_means_yes_for_cooking(self):
        self.ask()
        run(self.lis.handle("stop it"))
        self.assertTrue(self.said[-1].startswith("Stopped cooking"), self.said[-1])

    def test_hold_on_declines(self):
        self.ask()
        run(self.lis.handle("hold on"))
        self.assertEqual(self.said[-1], "Okay, still cooking.")
        self.assertIsNone(self.lis.pending_confirm())

    def test_anything_else_falls_through(self):
        self.ask()
        run(self.lis.handle("next"))
        self.assertTrue(self.said[-1].startswith("Step"), self.said[-1])
        self.assertIsNone(self.lis.pending_confirm())

    def test_spotify_question_sets_pending_and_yes_is_mapped(self):
        got = []
        saved = L.spotify_echo.followup
        L.spotify_echo.pending = lambda: "question"
        L.spotify_echo.followup = lambda t: got.append(t) or ("Playing it." if t in ("yes", "no") else None)
        try:
            self.lis.confirm = ("spotify", time.monotonic() + 15)
            run(self.lis.handle("affirmative"))
            self.assertEqual(got, ["yes"])
            self.assertEqual(self.said[-1], "Playing it.")
        finally:
            L.spotify_echo.followup = saved

    def test_music_question_arms_confirm(self):
        lis = self.lis
        saved = (L.spotify_echo.pending, L.ECHO_MUSIC)
        L.ECHO_MUSIC = True
        L.spotify_echo.pending = lambda: "question"
        try:
            lis.confirm = None
            lis.after_question("music", "Did you mean A, or B?")
            self.assertEqual(lis.pending_confirm(), "spotify")
        finally:
            L.spotify_echo.pending, L.ECHO_MUSIC = saved


if __name__ == "__main__":
    unittest.main(verbosity=1)
