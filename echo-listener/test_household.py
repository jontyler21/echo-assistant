"""Integration tests for the household features inside the listener: the vault refusal, voice messages,
sound watches, the TV volume guard and the painting guide, through Listener.household_hook() / message_capture().
Everything outside is a stub: no network, no audio, no Echo, no vault. Run: python3 -I test_household.py"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import echo_art_guide  # noqa: E402
import echo_ears  # noqa: E402
if not echo_ears.labels():      # model not downloaded: the class names these tests use are enough
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "yamnet_labels_subset.txt")) as _f:
        echo_ears._labels.extend(_f.read().split("\n"))
import echo_loud  # noqa: E402
import echo_messages  # noqa: E402
import echo_dogcam  # noqa: E402
import echo_lookup  # noqa: E402
import echo_news  # noqa: E402
import echo_notes  # noqa: E402


class VS:
    state = "idle"

    def set(self, state, **kw):
        self.state = state


class Household(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        # a small painting list of its own, so the test never reads the live Home Assistant folder
        with open(os.path.join(d, "list.json"), "w", encoding="utf-8") as f:
            json.dump([{"t": "Stacks of Wheat", "a": "Claude Monet", "y": "1890–91"}, {"t": "Water Lilies", "a": "Claude Monet", "y": "1906"},
                       {"t": "The Bedroom", "a": "Vincent van Gogh", "y": "1889"}], f)
        for patch in (mock.patch.object(echo_art_guide, "LIST", os.path.join(d, "list.json")),
                      mock.patch.object(echo_notes, "PATH", os.path.join(d, "notes.json")),
                      mock.patch.object(echo_ears, "SOUNDS", os.path.join(d, "sounds.json"))):
            patch.start()
            self.addCleanup(patch.stop)
        li = L.Listener.__new__(L.Listener)
        li.vs, li.lat, li.mute_until = VS(), {}, 0.0
        li.said, li.pages, li.played = [], [], []

        async def say(text, cache=True):
            li.said.append(text)

        async def go_page(url, name):
            li.pages.append(url)

        async def speak_wav(wav, show=True, probe=None):
            li.played.append(wav)
            return 0.01
        li.say, li.go_page, li.speak_wav = say, go_page, speak_wav
        li.msgbox = echo_messages.Box(os.path.join(d, "box"))
        li.msg_rec, li.want_audio, li.last_cmd_pcm, li.guide_prompt = None, False, None, None
        li.ears = echo_ears.Ears(lambda t: li.said.append(t), scorer=lambda b: [0.0] * 521, path=os.path.join(d, "sounds.json"))
        li.loud = echo_loud.Guard(press=lambda n: None, tv_on=lambda: True)
        li.local_tier = lambda: None
        self.li, self.dir = li, d
        L.ART_TITLE.update(raw="", seen=0.0)

    async def test_unrelated_speech_is_not_taken(self):
        for t in ("what time is it", "turn on the TV", "play some music", "leave a note buy milk"):
            self.assertFalse(await self.li.household_hook(t), t)
        self.assertEqual(self.li.said, [])

    async def test_the_news_is_read_from_the_headline_file(self):
        with mock.patch.object(echo_news, "PATH", os.path.join(self.dir, "news.json")):
            with open(echo_news.PATH, "w") as f:
                f.write('{"updated": %d, "items": [{"title": "A story", "source": "Nature"}]}' % time.time())
            self.assertTrue(await self.li.household_hook("Can you give me the news today?"))
        self.assertTrue(self.li.said[-1].startswith("Here are the top headlines."))     # no local model here: the titles are read
        with mock.patch.object(echo_lookup, "search", return_value=[]):                                # a topic: the lookup, not the headline file
            self.assertTrue(await self.li.household_hook("what is the latest news on the election"))
        self.assertEqual(self.li.said[-1], "I could not find anything about election.")

    async def test_news_brief_uses_the_local_model_and_falls_back(self):
        li = self.li
        with open(os.path.join(self.dir, "news.json"), "w") as f:
            f.write('{"updated": %d, "items": [{"title": "A story", "source": "Nature", "desc": "About a thing."}]}' % time.time())
        calls = []

        class Tier:
            def __init__(self, text, lease=False, busy=False):
                self.text, self._lease, self._busy = text, lease, busy

            def lease(self):
                return self._lease

            def busy(self):
                return self._busy

            def local(self, messages, think=False):
                calls.append(messages)
                if isinstance(self.text, Exception):
                    raise self.text
                return {"text": self.text}
        good = "Scientists reported a thing today, and it matters because it changes how researchers think about the problem."
        with mock.patch.object(echo_news, "PATH", os.path.join(self.dir, "news.json")):
            for tier, want_local in ((Tier(good), True), (Tier(good, lease=True), False), (Tier(good, busy=True), False),
                                     (Tier(RuntimeError("down")), False), (Tier("ESCALATE"), False), (Tier("ok"), False), (None, False)):
                li.local_tier = lambda t=tier: t
                calls.clear()
                li.said.clear()
                self.assertTrue(await li.household_hook("give me the news today"))
                self.assertEqual(bool(calls), tier is not None and not tier._lease and not tier._busy)
                self.assertEqual(li.said[-1], good if want_local else "Here are the top headlines. First: A story, from Nature.")
            li.local_tier = lambda: Tier(good)
            li.said.clear()
            await li.household_hook("read me the headlines")                  # headlines are read as they are
            self.assertEqual(li.said[-1], "Here are the top headlines. First: A story, from Nature.")

    async def test_topic_lookup_searches_then_the_local_model_sums_up(self):
        li = self.li
        results = [{"title": "Episode about bridges", "text": "They discuss it.", "source": "youtube.com"}]
        asked = []

        class Tier:
            def lease(self):
                return False

            def busy(self):
                return False

            def local(self, messages, think=False):
                asked.append(messages)
                return {"text": "Scientists covered the Mars rover this week, and the mission team discussed what it means for sample return."}
        li.local_tier = lambda: Tier()
        with mock.patch.object(echo_lookup, "search", side_effect=lambda t, *a: results):
            self.assertTrue(await li.household_hook("What are the Mars headlines?"))
            self.assertTrue(li.said[-1].startswith("Scientists covered the Mars rover"))
            self.assertIn("Topic: Mars", asked[0][1]["content"])
            li.local_tier = lambda: None                                    # no model: the titles are read
            self.assertTrue(await li.household_hook("any news about Canada"))
            self.assertEqual(li.said[-1], "Here is what I found about Canada. First: Episode about bridges.")
        with mock.patch.object(echo_lookup, "search", return_value=[]):
            self.assertTrue(await li.household_hook("look up the Mars rover"))
            self.assertEqual(li.said[-1], "I could not find anything about Mars rover.")

    async def test_a_cut_off_answer_keeps_only_whole_sentences(self):
        class Tier:
            def lease(self):
                return False

            def busy(self):
                return False

            def local(self, messages, think=False):
                return {"text": "The first topic is a long story about a thing that happened. The second one is another story about people. A third is cut off mid"}
        self.li.local_tier = lambda: Tier()
        speech = await self.li._local_speech([{"role": "user", "content": "x"}])
        self.assertEqual(speech, "The first topic is a long story about a thing that happened. The second one is another story about people.")

    async def test_a_known_show_is_read_from_its_own_feed(self):
        li = self.li
        items = [{"title": "A BRIDGE FOR THE HARBOR", "date": "2026-12-08"}, {"title": "Old MILL REOPENS", "date": "2026-12-10"}]
        asked = []

        class Tier:
            def lease(self):
                return False

            def busy(self):
                return False

            def local(self, messages, think=False):
                asked.append(messages)
                return {"text": "Morning Signals covered the harbor bridge and the old mill this week, plus a look at what comes next."}
        with mock.patch.object(echo_lookup, "fetch_feed", return_value=items), mock.patch.object(echo_lookup, "BUILTIN_FEEDS", {"Morning Signals": {"url": "https://x/feed"}}), mock.patch.object(echo_lookup, "search", side_effect=AssertionError("no web search")):
            li.local_tier = lambda: Tier()
            self.assertTrue(await li.household_hook("What are the Morning Signals headlines?"))
            self.assertTrue(li.said[-1].startswith("Morning Signals covered the harbor"))
            self.assertIn("- A BRIDGE FOR THE HARBOR", asked[0][1]["content"])
            li.local_tier = lambda: None
            self.assertTrue(await li.household_hook("morning signals headlines"))
            self.assertEqual(li.said[-1], "The latest from Morning Signals. First: A BRIDGE FOR THE HARBOR. Second: Old MILL REOPENS.")
        with mock.patch.object(echo_lookup, "fetch_feed", return_value=[]), mock.patch.object(echo_lookup, "BUILTIN_FEEDS", {"Morning Signals": {"url": "https://x/feed"}}), mock.patch.object(echo_lookup, "search", return_value=[]):
            self.assertTrue(await li.household_hook("what are the Morning Signals headlines"))      # the feed is down: the search runs
            self.assertEqual(li.said[-1], "I could not find anything about Morning Signals.")

    async def test_privacy_mode_by_voice_goes_to_the_camera_switch_not_the_old_pause(self):
        calls = []

        class FakeHA:
            def __init__(self, *a, **k):
                pass

            def service(self, domain, service, data):
                calls.append((domain, service, data))
        with mock.patch.object(L.echo_lists, "HAClient", FakeHA):
            self.assertTrue(await self.li.household_hook("turn on privacy mode"))
            self.assertTrue(await self.li.household_hook("turn off the privacy mode"))
        self.assertEqual([c[1] for c in calls], ["turn_on", "turn_off"])
        self.assertIn("lens is covered", self.li.said[-2])

    async def test_vault(self):
        for t in ("Vault: try the second lens", "search my vault for the router", "read my recent voice captures"):
            self.assertTrue(await self.li.household_hook(t), t)
            self.assertEqual(self.li.said[-1], echo_notes.VAULT_REPLY)
        self.assertEqual(echo_notes.handle("read", {}), "There are no notes.")

    async def test_message_record_save_play(self):
        li = self.li
        self.assertTrue(await li.household_hook("leave a message for Alice"))
        self.assertEqual(li.said[-1], "Okay. What is the message for Alice?")
        self.assertTrue(li.want_audio and li.msg_rec["to"] == "Alice")
        li.last_cmd_pcm = b"\x10\x00" * 32000            # the command that follows: 2 s of audio
        self.assertTrue(await li.message_capture("dinner is at seven"))
        self.assertEqual(li.said[-1], "Saved your message for Alice.")
        self.assertEqual((li.msg_rec, li.want_audio, li.last_cmd_pcm), (None, False, None))
        self.assertEqual(len(li.msgbox.list()), 1)
        self.assertIn("Message for Alice", echo_notes.handle("read", {}))          # the card on the dashboard
        li.said.clear()
        self.assertTrue(await li.household_hook("play the messages"))                # not Spotify: the hook runs first
        self.assertTrue(li.said[0].startswith("Message for Alice, left at "))
        self.assertEqual(len(li.played), 1)
        self.assertEqual(li.played[0][:4], b"RIFF")
        self.assertEqual(li.msgbox.list(), [])                                       # heard = gone
        self.assertEqual(echo_notes.handle("read", {}), "There are no notes.")
        self.assertTrue(await li.household_hook("any messages"))
        self.assertEqual(li.said[-1], "There are no messages.")

    async def test_message_cancel_expiry_and_silence(self):
        li = self.li
        await li.household_hook("leave a message")
        self.assertTrue(await li.message_capture("never mind"))
        self.assertEqual((li.said[-1], li.msgbox.list()), ("Okay, no message.", []))
        await li.household_hook("leave a message")
        self.assertTrue(await li.message_capture("anything"))                        # no audio kept
        self.assertIn("did not catch", li.said[-1])
        await li.household_hook("leave a message")
        li.msg_rec["until"] = time.monotonic() - 1
        li.last_cmd_pcm = b"\x10\x00" * 32000
        self.assertFalse(await li.message_capture("turn on the TV"))                 # too late: an ordinary command
        self.assertEqual((li.msg_rec, li.want_audio, li.last_cmd_pcm), (None, False, None))

    async def test_message_said_in_one_breath_becomes_a_note(self):
        self.assertTrue(await self.li.household_hook("leave a message for Alice saying dinner is at seven"))
        self.assertEqual(self.li.said[-1], "I left it as a note.")
        self.assertIn("For Alice: Dinner is at seven", echo_notes.handle("read", {}))
        self.assertEqual((self.li.msg_rec, self.li.want_audio), (None, False))

    async def test_painting_guide(self):
        li = self.li
        self.assertTrue(await li.household_hook("what painting is this"))
        self.assertIn("have not seen a painting", li.said[-1])
        L.ART_TITLE.update(raw="Stacks of Wheat | Claude Monet | 1890–91", seen=time.monotonic())
        self.assertTrue(await li.household_hook("who painted this"))
        self.assertEqual(li.said[-1], "That's Stacks of Wheat, by Claude Monet, 1890 to 91.")
        self.assertTrue(await li.household_hook("show me more by this artist"))
        self.assertIn("art.html?sec=3600&n=", li.pages[-1])
        self.assertFalse(await li.household_hook("tell me about this painting"))      # on to the AI path ...
        self.assertIn('"Stacks of Wheat" by Claude Monet', li.guide_prompt)           # ... with the painting named
        self.assertIn("&n=1", li.pages[-1])
        L.ART_TITLE["seen"] = time.monotonic() - echo_art_guide_fresh() - 5
        self.assertTrue(await li.household_hook("who painted this"))
        self.assertIn("have not seen a painting", li.said[-1])

    async def test_ears_and_volume_guard(self):
        li = self.li
        self.assertTrue(await li.household_hook("tell me when the doorbell rings"))
        self.assertIn("doorbell", li.said[-1])
        self.assertTrue(li.ears.active())
        self.assertTrue(await li.household_hook("keep the TV volume steady"))
        self.assertTrue(li.loud.on)
        self.assertTrue(await li.household_hook("stop guarding the volume"))
        self.assertFalse(li.loud.on)

    async def test_ears_off_means_phrase_is_left_alone(self):
        self.li.ears = None
        self.assertFalse(await self.li.household_hook("tell me when the dryer buzzes"))

    async def test_a_failure_is_spoken_not_raised(self):
        with mock.patch.object(echo_notes, "vault_request", side_effect=RuntimeError("boom")):
            self.assertTrue(await self.li.household_hook("vault: x"))
        self.assertEqual(self.li.said[-1], "Sorry, that did not work.")


def echo_art_guide_fresh():
    import echo_art_guide
    return echo_art_guide.FRESH_S


if __name__ == "__main__":
    unittest.main()
