#!/usr/bin/env python3
"""Tests for voice_commands.py.  Run:  python3 -I test_voice_commands.py   (stdlib only)"""
import ast
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)            # -I does not add the script's folder
import voice_commands as vc  # noqa: E402

with open(os.path.join(HERE, "commands.json")) as _f:
    SPEC = json.load(_f)
M = vc.match


def sample_iter():
    for c in SPEC["commands"]:
        for s in c["samples"]:
            if isinstance(s, str):
                yield c["intent"], s, {}
            else:
                yield c["intent"], s["text"], s["ctx"]


class TestSpecSamples(unittest.TestCase):
    def test_every_sample_matches_its_intent(self):
        bad = [(i, t, M(t, ctx)[0]) for i, t, ctx in sample_iter() if M(t, ctx)[0] != i]
        self.assertEqual(bad, [])

    def test_at_least_five_samples_each(self):
        for c in SPEC["commands"]:
            self.assertGreaterEqual(len(c["samples"]), 5, c["intent"])

    def test_spec_and_matcher_cover_the_same_intents(self):
        spec = {c["intent"] for c in SPEC["commands"]}
        helpers = {"bare.stop", "bare.cancel"}        # resolved to other intents by context
        self.assertEqual(spec, set(vc.INTENT_NAMES) - helpers)

    def test_spec_fields(self):
        for c in SPEC["commands"]:
            for k in ("intent", "area", "priority", "status", "action", "maps_to", "reply", "confirm", "failure", "safety"):
                self.assertIn(k, c, c["intent"])
            self.assertIn(c["priority"], ("must", "nice", "later"))
            self.assertIn(c["status"], ("exists", "extend", "new"))


class TestMishearings(unittest.TestCase):
    def test_claude_aliases_open(self):
        for a in ("Claude", "clog", "cloud", "clawed", "clod", "claud", "clawd", "klaud", "Claudia", "claw", "clogged"):
            self.assertEqual(M(f"open {a}")[0], "claude.open", a)

    def test_claude_aliases_ask(self):
        for a in ("Claude", "Clog", "Cloud", "Clawed", "Clod", "Clot", "Claudia"):
            it, args = M(f"{a}, what's the tallest mountain in Europe?")
            self.assertEqual(it, "claude.ask", a)
            self.assertEqual(args["text"], "what's the tallest mountain in Europe")

    def test_claude_alias_with_specific_intent(self):
        self.assertEqual(M("clawed, does anything need me")[0], "claude.attention")
        self.assertEqual(M("Cloud, what are you working on?")[0], "claude.status")
        self.assertEqual(M("hey clog, is the dog on the bed?")[0], "dog.on_bed")
        self.assertEqual(M("clod play some jazz")[0], "spotify.play_genre")

    def test_ask_claude_always_goes_to_claude(self):
        self.assertEqual(M("ask Claude to play some jazz")[0], "claude.ask")
        self.assertEqual(M("tell Claude where the dog is")[0], "claude.ask")

    def test_wake_word_removed(self):
        self.assertEqual(M("Hey Jarvis, where's the dog?")[0], "dog.where")
        self.assertEqual(M("Jarvis pause the music")[0], "spotify.pause")
        self.assertEqual(M("ok jarvis, next song")[0], "spotify.next")

    def test_spotify_aliases(self):
        for a in ("Spotify", "spotty fy", "spot a fy", "spotifi", "spot if i", "spotted fly"):
            self.assertEqual(M(f"open {a}")[0], "spotify.open", a)
            self.assertEqual(M(f"pause {a}")[0], "spotify.pause", a)
        self.assertEqual(M("play Abbey Road on spotty fy")[1]["query"], "abbey road")

    def test_dog_aliases(self):
        for a in ("dog", "doggy", "doggo", "pup", "puppy", "pooch"):
            self.assertEqual(M(f"where's the {a}")[0], "dog.where", a)

    def test_session_letter_names(self):
        self.assertEqual(M("switch to nova eff eff")[1]["session"], {"name": "ff"})
        self.assertEqual(M("switch to nova f f")[1]["session"], {"name": "ff"})
        self.assertEqual(M("go to nova seven see")[1]["session"], {"name": "7c"})
        self.assertEqual(M("go to nova 7c")[1]["session"], {"name": "7c"})
        self.assertEqual(M("switch to session two")[1]["session"], {"index": 2})
        self.assertEqual(M("the last session")[1]["session"], {"index": -1})


NEGATIVE = [
    # Home Assistant's own intents and automations must reach HA untouched
    "what's the weather", "what's the weather like tomorrow", "will it rain today", "is it going to be cloudy",
    "what is the cloud cover tomorrow", "will there be cloud tomorrow", "what time is it", "what's the date",
    "pause the timer",   # timers are the listener's since 2026-11-25 (echo_timers.py): see test_echo_timers.py
    "turn on the kitchen lights", "turn off the bedroom light",
    "set the thermostat to 70", "turn up the heat", "what's the temperature", "what's the humidity",
    "turn it up", "turn it down", "volume up", "volume down", "louder", "quieter", "set the volume to 5", "volume 7",
    "lock the front door", "is the front door locked", "is the garage door open", "who is home", "is anyone home",
    "where is my phone", "add milk to the shopping list", "what's on my shopping list", "good night", "good morning",
    "dim the screen", "screen brighter", "tell me a joke", "is the drain clogged",   # calendar: agenda.* since 2026-11-25
    "turn on the fan", "open the garage", "show me the front door camera", "what's the temperature in the dog's room",
    "how long until sunset", "start the vacuum", "close the blinds", "is it dark outside",
]
CONTEXT_ONLY = ["stop", "pause", "cancel", "never mind", "yes", "no", "okay", "wait"]


class TestNegatives(unittest.TestCase):
    def test_home_assistant_phrases_not_captured(self):
        caught = [(t, M(t)) for t in NEGATIVE if M(t)[0] is not None]
        self.assertEqual(caught, [])

    def test_ha_phrases_not_captured_while_music_plays(self):
        caught = [(t, M(t, {"music_playing": True})) for t in NEGATIVE if M(t, {"music_playing": True})[0] is not None]
        self.assertEqual(caught, [])

    def test_bare_words_go_to_ha_without_context(self):
        for t in CONTEXT_ONLY:
            self.assertEqual(M(t), (None, {}), t)

    def test_empty(self):
        self.assertEqual(M(""), (None, {}))
        self.assertEqual(M("Hey Jarvis."), (None, {}))


class TestContext(unittest.TestCase):
    def test_stop_priority(self):
        self.assertEqual(M("stop", {"pending_confirm": True, "music_playing": True})[0], "confirm.no")
        self.assertEqual(M("stop", {"claude_inflight": True, "music_playing": True})[0], "claude.cancel")
        self.assertEqual(M("stop", {"music_playing": True})[0], "spotify.pause")
        self.assertEqual(M("stop")[0], None)

    def test_cancel_never_pauses_music(self):
        self.assertEqual(M("cancel", {"music_playing": True})[0], None)        # HA: cancel its timer
        self.assertEqual(M("cancel", {"claude_inflight": True})[0], "claude.cancel")

    def test_yes_no_only_when_pending(self):
        self.assertEqual(M("yes", {"pending_confirm": True})[0], "confirm.yes")
        self.assertEqual(M("no", {"pending_confirm": True})[0], "confirm.no")
        self.assertEqual(M("yes")[0], None)
        self.assertEqual(M("no")[0], None)

    def test_explicit_music_words_need_no_context(self):
        self.assertEqual(M("pause the music")[0], "spotify.pause")
        self.assertEqual(M("stop the music")[0], "spotify.pause")


class TestArgs(unittest.TestCase):
    def test_play_query(self):
        self.assertEqual(M("play Hey Jude by the Beatles")[1], {"query": "hey jude", "kind": "track", "artist": "the beatles"})
        self.assertEqual(M("play the album Abbey Road")[1], {"query": "abbey road", "kind": "album"})
        self.assertEqual(M("play the podcast Slow Spoon")[1], {"query": "slow spoon", "kind": "show"})
        self.assertEqual(M("play Rumours album")[1], {"query": "rumours", "kind": "album"})

    def test_genre_and_playlists(self):
        self.assertEqual(M("play some jazz")[1], {"mood": "jazz"})
        self.assertEqual(M("play music for sleeping")[1], {"mood": "sleeping"})
        self.assertEqual(M("play my Discover Weekly")[1], {"name": "discover weekly"})
        self.assertEqual(M("shuffle my road trip playlist")[1], {"name": "road trip"})
        self.assertEqual(M("shuffle my liked songs")[1], {"shuffle": True})

    def test_shuffle_repeat(self):
        self.assertEqual(M("shuffle on")[1], {"state": True})
        self.assertEqual(M("turn off shuffle")[1], {"state": False})
        self.assertEqual(M("stop shuffling")[1], {"state": False})
        self.assertEqual(M("repeat this song")[1], {"state": "track"})
        self.assertEqual(M("repeat the playlist")[1], {"state": "context"})
        self.assertEqual(M("turn off repeat")[1], {"state": "off"})

    def test_seek(self):
        self.assertEqual(M("skip ahead 30 seconds")[1], {"seconds": 30})
        self.assertEqual(M("go back 30 seconds")[1], {"seconds": -30})
        self.assertEqual(M("rewind")[1], {"seconds": -30})
        self.assertEqual(M("jump forward 2 minutes")[1], {"seconds": 120})
        self.assertEqual(M("rewind ten seconds")[1], {"seconds": -10})

    def test_sleep_timer(self):
        self.assertEqual(M("stop the music in 30 minutes")[1], {"seconds": 1800})
        self.assertEqual(M("set a sleep timer for half an hour")[1], {"seconds": 1800})
        self.assertEqual(M("turn off the music in an hour")[1], {"seconds": 3600})
        self.assertEqual(M("stop the music after this song")[1], {"seconds": "end_of_track"})
        self.assertEqual(M("sleep timer forty five minutes")[1], {"seconds": 2700})

    def test_volume(self):
        self.assertEqual(M("set the music volume to 6"), ("volume.set", {"level": 6}))
        self.assertEqual(M("music volume four"), ("volume.set", {"level": 4}))
        self.assertEqual(M("turn the music all the way up"), ("volume.set", {"level": "max"}))

    def test_claude_tell(self):
        it, a = M("tell session f f to run the tests")
        self.assertEqual((it, a), ("claude.tell", {"session": {"name": "ff"}, "text": "run the tests"}))
        it, a = M("tell the current session to commit when it is done")
        self.assertEqual((it, a["text"]), ("claude.tell", "commit when it is done"))

    def test_dog_alert_events(self):
        cases = {"tell me when the dog leaves the bed": "bed_off", "let me know when the dog gets on the bed": "bed_on",
                 "let me know when the dog wakes up": "moves", "tell me when the dog comes back": "seen",
                 "wake me up if the dog leaves the room": "gone", "alert me if the dog gets on the couch": "furniture",
                 "tell me when the dog falls asleep": "rests", "tell me when the dog does a backflip": None}
        for t, ev in cases.items():
            it, a = M(t)
            self.assertEqual((it, a["event"]), ("dog.alert", ev), t)

    def test_misc(self):
        self.assertEqual(M("set up the couch region")[1], {"region": "couch"})
        self.assertEqual(M("turn on person detection")[1], {"state": True})
        self.assertEqual(M("mute the dog alerts")[1], {"quiet": True})
        self.assertEqual(M("turn on the dog alerts")[1], {"quiet": False})
        self.assertEqual(M("move the music to the computer")[1], {"device": "computer"})


class TestHelpers(unittest.TestCase):
    NAMES = ["nova-ff", "nova-f4", "nova-f8", "nova-7c", "nova-d6", "nova-82"]

    def test_resolve_session(self):
        r = vc.resolve_session
        self.assertEqual(r({"index": 2}, self.NAMES), "nova-f4")
        self.assertEqual(r({"index": -1}, self.NAMES), "nova-82")
        self.assertEqual(r({"index": 9}, self.NAMES), None)
        self.assertEqual(r({"name": "ff"}, self.NAMES), "nova-ff")
        self.assertEqual(r({"name": "7c"}, self.NAMES), "nova-7c")
        self.assertEqual(r({"name": "f"}, self.NAMES), None)          # ambiguous: ff, f4, f8
        self.assertEqual(r(None, self.NAMES), None)

    def test_parse_duration(self):
        d = vc.parse_duration
        self.assertEqual(d("30 minutes"), 1800)
        self.assertEqual(d("an hour and a half"), 5400)
        self.assertEqual(d("two hours"), 7200)
        self.assertEqual(d("90 seconds"), 90)
        self.assertEqual(d("45"), 2700)
        self.assertEqual(d("banana"), None)

    def test_volume_never_exceeds_cap(self):
        vt = vc.volume_target
        for cap in (6, 10, 15):
            for cur in range(0, 16):
                for it, a in (("volume.up", {}), ("volume.set", {"level": "max"}), ("volume.set", {"level": 15}),
                              ("volume.set", {"level": 99}), ("volume.set", {"level": 3}), ("volume.down", {})):
                    t, _ = vt(it, a, cur, cap)
                    self.assertTrue(t <= max(cap, cur), (it, a, cur, cap, t))   # never raised past the cap
                    self.assertTrue(t <= cur + 4, (it, a, cur, cap, t))         # never a big jump
                    if cur >= cap and it != "volume.down" and a.get("level") != 3:
                        self.assertEqual(t, cur)                                 # at/over cap: unchanged
        self.assertEqual(vt("volume.up", {}, 5, 15), (7, False))
        self.assertEqual(vt("volume.set", {"level": "max"}, 5, 15), (7, False))   # one step, no jump
        self.assertEqual(vt("volume.set", {"level": 12}, 5, 10), (9, True))        # +4 at most per command
        self.assertEqual(vt("volume.set", {"level": 12}, 8, 10), (10, True))       # then the cap
        self.assertEqual(vt("volume.set", {"level": 50}, 3, 15), (7, True))        # misheard "fifty"
        self.assertEqual(vt("volume.set", {"level": 6}, 4, 15), (6, False))
        self.assertEqual(vt("volume.set", {"level": 3}, 12, 10), (3, False))      # lowering always works
        self.assertEqual(vt("volume.down", {}, 2, 10), (1, False))

    def test_destructive(self):
        for t in ("delete the old branch", "git push --force", "deploy to prod", "place the order", "run it with sudo",
                  "rm -rf build", "send my password", "approve all", "reset the database"):
            self.assertTrue(vc.is_destructive(t), t)
        for t in ("run the tests", "should I rerun the eval on the new branch?", "write the handoff", "yes"):
            self.assertFalse(vc.is_destructive(t), t)


class TestReplies(unittest.TestCase):
    NOW = time.time()

    def iso(self, ago_s):
        import datetime
        return datetime.datetime.fromtimestamp(self.NOW - ago_s, datetime.timezone.utc).isoformat(timespec="seconds")

    def status(self, **kw):
        st = {"paused": False, "camera_ok": True, "dark": False, "luma": 120, "person_detection": False,
              "regions": {"bed": [0.1, 0.5, 0.6, 1.0]}, "timeline": [],
              "state": {"dog_visible": True, "activity": "lying", "region": "bed", "person": False,
                        "last_seen": self.iso(5), "since": {"activity": self.iso(600)}},
              "bed": {"on": True, "since": self.iso(42 * 60), "minutes": 42}}
        for k, v in kw.items():
            if k in st["state"] and k not in st:
                st["state"][k] = v
            else:
                st[k] = v
        return st

    def test_dog_on_bed(self):
        self.assertEqual(vc.dog_reply("dog.where", self.status(), self.NOW), "The dog is on the bed, lying down.")
        self.assertEqual(vc.dog_reply("dog.on_bed", self.status(), self.NOW), "Yes, the dog has been on the bed for 42 minutes.")
        self.assertTrue(vc.dog_reply("dog.bed_time", self.status(), self.NOW).startswith("About 42 minutes, since "))

    def test_dog_gone(self):
        st = self.status(dog_visible=False, activity="absent", region="none", bed={"on": False, "since": None, "minutes": 0},
                         last_seen=self.iso(20 * 60))
        r = vc.dog_reply("dog.where", st, self.NOW)
        self.assertTrue(r.startswith("I do not see the dog. The dog was last seen at "), r)
        self.assertTrue(r.endswith("20 minutes ago."), r)

    def test_dark_paused_camera(self):
        self.assertTrue(vc.dog_reply("dog.where", self.status(dark=True), self.NOW).startswith("It is too dark in there"))
        self.assertTrue(vc.dog_reply("dog.where", self.status(paused=True), self.NOW).startswith("Dog watching is paused"))
        self.assertEqual(vc.dog_reply("dog.where", self.status(camera_ok=False), self.NOW),
                         "The camera is not sending pictures right now.")
        self.assertEqual(vc.dog_reply("dog.where", None, self.NOW), vc.DOG_OFF_REPLY)
        self.assertEqual(vc.dog_reply("dog.pause", None, self.NOW), vc.DOG_OFF_REPLY)   # dogwatch stopped (11-23)
        self.assertIn("Brightness 3", vc.dog_reply("dog.dark", self.status(dark=True, luma=3), self.NOW))

    def test_no_bed_region(self):
        self.assertEqual(vc.dog_reply("dog.on_bed", self.status(regions={}), self.NOW),
                         "The bed is not marked yet. Say: calibrate the bed.")

    def test_person_and_move(self):
        self.assertEqual(vc.dog_reply("dog.person", self.status(), self.NOW), "Person detection is off, so I can not tell.")
        self.assertEqual(vc.dog_reply("dog.person", self.status(person_detection=True), self.NOW), "No one is in view.")
        st = self.status(timeline=[{"t": self.iso(1200), "field": "activity", "old": "moving", "new": "lying"}])
        self.assertTrue(vc.dog_reply("dog.last_move", st, self.NOW).endswith("20 minutes ago."))
        self.assertEqual(vc.dog_reply("dog.last_move", self.status(activity="moving"), self.NOW), "The dog is moving right now.")

    def test_sessions_and_attention(self):
        rows = [{"name": "nova-ff", "status": "busy"}, {"name": "nova-f4", "status": "busy"},
                {"name": "nova-7c", "status": "idle"}]
        self.assertEqual(vc.sessions_reply(rows), "Three sessions. Busy: nova F F and nova F 4. The rest are idle.")
        self.assertEqual(vc.sessions_reply([]), "No Claude sessions are running.")
        self.assertEqual(vc.attention_reply([]), "Nothing needs you right now.")
        self.assertEqual(vc.attention_reply(["nova-ff"]), "Nova F F needs you.")
        self.assertEqual(vc.attention_reply({"nova-ff": "ask", "nova-7c": "approval"}),
                         "Nova 7 C is waiting for approval and nova F F has a question.")
        self.assertEqual(vc.speak_session("nova-7c"), "nova 7 C")


class TestPurity(unittest.TestCase):
    def test_stdlib_only_and_no_listener_import(self):
        with open(os.path.join(HERE, "voice_commands.py")) as f:
            tree = ast.parse(f.read())
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods |= {a.name.split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add((n.module or "").split(".")[0])
        allowed = {"__future__", "difflib", "os", "re", "json", "sys", "datetime"}
        self.assertTrue(mods <= allowed, mods - allowed)
        self.assertNotIn("echo_listener", sys.modules)

    def test_fast_enough(self):
        t0 = time.perf_counter()
        for _ in range(20):
            for _, t, ctx in sample_iter():
                M(t, ctx)
        per = (time.perf_counter() - t0) / (20 * sum(1 for _ in sample_iter()))
        self.assertLess(per, 0.005)       # well under 5 ms per transcript



class TestVideoCommands(unittest.TestCase):
    def test_show_video_phrasings(self):
        for t in ("show the video", "show me the video", "show the podcast video", "watch this",
                  "full screen video", "play the video", "Hey Jarvis, show the video.", "fullscreen",
                  "watch it full screen"):
            self.assertEqual(M(t)[0], "spotify.show_video", t)

    def test_hide_video_phrasings(self):
        for t in ("hide the video", "close the video", "back to the dashboard", "show the dashboard",
                  "go back to the dashboard", "open the dashboard please"):
            self.assertEqual(M(t)[0], "spotify.hide_video", t)

    def test_no_clash(self):
        self.assertEqual(M("go home")[0], "nav.home")
        self.assertEqual(M("back to the home screen")[0], "nav.home")
        self.assertEqual(M("show the claude dashboard")[0], "claude.open")
        self.assertEqual(M("show me the dog video")[0], "dog.show")
        self.assertEqual(M("watch the dog")[0], "dog.resume")
        self.assertEqual(M("play the video game soundtrack")[0], "spotify.play")
        self.assertEqual(M("play some video game music")[0], "spotify.play_genre")
        self.assertEqual(M("pause the podcast")[0], "spotify.pause")

class TestCtxWiring(unittest.TestCase):
    """S0: the listener passes ctx from echo_timers.TimerManager.ctx(); these are the words it decides."""

    def test_bare_words_without_ctx_go_to_ha(self):
        for w in ("stop", "cancel", "yes", "no", "okay", "never mind"):
            self.assertEqual(M(w), (None, {}), w)

    def test_timer_alert_ctx(self):
        for w in ("stop", "cancel", "okay", "yes", "no", "be quiet", "never mind"):
            self.assertEqual(M(w, {"timer_alert": True})[0], "timer.ack", w)

    def test_sleep_timer_ctx(self):
        self.assertEqual(M("cancel", {"sleep_timer": True})[0], "spotify.sleep_cancel")
        self.assertEqual(M("cancel", {"sleep_timer": True, "timer_alert": True})[0], "timer.ack")
        self.assertEqual(M("stop", {"sleep_timer": True})[0], None)

    def test_confirm_ctx_still_works(self):
        self.assertEqual(M("yes", {"pending_confirm": True})[0], "confirm.yes")
        self.assertEqual(M("no", {"pending_confirm": True})[0], "confirm.no")
        self.assertEqual(M("cancel", {"pending_confirm": True})[0], "confirm.no")

    def test_timer_phrases_and_sleep_do_not_clash(self):
        self.assertEqual(M("set a sleep timer for 20 minutes")[0], "spotify.sleep_timer")
        self.assertEqual(M("cancel the sleep timer")[0], "spotify.sleep_cancel")
        self.assertEqual(M("set a pasta timer for 9 minutes")[0], "timer.set")
        self.assertEqual(M("add milk to the shopping list"), (None, {}))
        self.assertEqual(M("put this on repeat")[0], "spotify.repeat")


if __name__ == "__main__":
    unittest.main(verbosity=1)
