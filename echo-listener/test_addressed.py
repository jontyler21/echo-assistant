"""Offline tests for echo_addressed.py and what echo_brain.decide makes of it. No model: replies and their probabilities are canned.
Run: python3 -I test_addressed.py"""
import json
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_addressed as A  # noqa: E402
import echo_brain as B  # noqa: E402

OPEN = [B.OPEN_MIC, "no timers", "no music"]


def reply(name, args=None, ignore=None):
    """A reply as llama-server sends it. ignore: how likely the model thought `ignore` was."""
    r = {"choices": [{"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": json.dumps(args or {})}}]}, "finish_reason": "tool_calls"}]}
    if ignore is not None:
        def token(t, **p):
            return {"token": t, "logprob": 0.0, "top_logprobs": [{"token": k, "logprob": math.log(v)} for k, v in (p or {t: 1.0}).items()]}
        r["choices"][0]["logprobs"] = {"content": [token("<|tool_call>"), token("call"), token(":"), token(name, **{"ignore": ignore * 0.9, "ign": ignore * 0.1, "answer": 1 - ignore}), token("{}")]}
    return r


class Post:
    def __init__(self, *replies):
        self.replies, self.bodies = list(replies), []

    def __call__(self, body):
        self.bodies.append(body)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Lean(unittest.TestCase):
    def test_reads_the_word_that_names_the_tool(self):
        self.assertAlmostEqual(A.lean(reply("answer", {"text": "Hm."}, 0.3)), 0.3)

    def test_other_ways_to_write_a_call(self):
        for before in ('{"name": "', "<function="):
            r = {"choices": [{"logprobs": {"content": [{"token": before, "top_logprobs": []}, {"token": "ignore", "top_logprobs": [{"token": "ignore", "logprob": math.log(0.6)}]}]}}]}
            self.assertAlmostEqual(A.lean(r), 0.6)

    def test_a_server_that_does_not_say(self):
        for r in (reply("ignore"), {}, {"choices": []}, {"choices": [{"logprobs": None}]}, {"choices": [{"logprobs": {"content": [{"token": "call:"}, {"token": "x"}]}}]},
                  {"choices": [{"logprobs": {"content": [{"token": None}]}}]}):
            self.assertIsNone(A.lean(r))


class Remark(unittest.TestCase):
    """The same doubt in the model, and the wording decides."""

    def test_talk_and_requests(self):
        for t in ("he plays guitar in some band downtown", "so anyway I told my boss I need friday off", "what did the doctor say about your knee", "Yeah. We're pretty excited.",
                  "I don\u2019t think she\u2019s coming"):
            self.assertGreater(A.remark(t, 0.3), A.IGNORE_ABOVE, t)
        for t in ("turn the volume down", "what's the weather like this weekend", "could you remind me to take the trash out at eight", "louder", "add olive oil and garlic to my list", "and tomorrow",
                  "how do you spell necessary", "how long do you cook a turkey", "thank you", "we're out of milk, put it on the list"):
            self.assertLess(A.remark(t, 0.3), A.IGNORE_ABOVE, t)

    def test_a_model_that_is_sure_counts_more(self):
        t = "we need more coffee filters"
        self.assertLess(A.remark(t, 0.001), A.remark(t, 0.2))
        self.assertLess(A.remark(t, 0.001), A.IGNORE_ABOVE)

    def test_nothing_breaks_it(self):
        for t in ("", "?!", "\u00e9\u00e8", "a" * 5000, "and " * 3000):
            for p in (0.0, 1.0):
                self.assertTrue(math.isfinite(A.remark(t, p)))


class Decide(unittest.TestCase):
    def names(self, text, *replies, history=(), facts=OPEN, **kw):
        self.post = Post(*replies)
        return [c.name for c in B.decide(self.post, text, history, None, facts, **kw)]

    def setUp(self):
        B._no_logprobs = False
        self.addCleanup(setattr, B, "_no_logprobs", False)

    MUSIC = ("music", {"action": "play", "query": "guitar"})
    TALK = "he plays guitar in some band downtown"

    def test_a_doubtful_choice_for_a_remark_is_dropped_without_asking_again(self):
        self.assertEqual(self.names(self.TALK, reply(*self.MUSIC, 0.18)), ["ignore"])
        self.assertEqual(len(self.post.bodies), 1)
        self.assertEqual(B.decide(Post(reply(*self.MUSIC, 0.18)), self.TALK, (), None, OPEN)[0].args, {"instead_of": "music"})

    def test_a_request_is_carried_out(self):
        self.assertEqual(self.names("play some guitar music", reply(*self.MUSIC, 0.18)), ["music"])

    def test_when_it_was_surely_meant_for_it_the_model_decides_alone(self):
        for kw in ({"facts": [B.NAMED]}, {"named": True}, {"history": [{"role": "user", "content": "play something"}, {"role": "assistant", "content": "What should I play?"}]}):
            self.assertEqual(self.names(self.TALK, reply(*self.MUSIC, 0.18), **kw), ["music"], kw)
        self.assertEqual(self.names(self.TALK + ", Jarvis", reply(*self.MUSIC, 0.18)), ["music"])

    def test_an_ignored_command_is_asked_once_more_as_said_to_it(self):
        self.assertEqual(self.names("skip this song", reply("ignore", {}, 0.77), reply("music", {"action": "next"}, 0.1)), ["music"])
        last = self.post.bodies[1]["messages"][-1]["content"]
        self.assertIn(B.NAMED, last)
        self.assertNotIn(B.OPEN_MIC, last)
        self.assertIn("no timers", last)

    def test_the_second_try_counts_only_when_there_is_something_to_do(self):
        for second in (reply("answer", {"text": "What can I do for you?"}, 0.1), reply("ignore", {}, 0.6), TimeoutError()):
            self.assertEqual(self.names("skip this song", reply("ignore", {}, 0.77), second), ["ignore"])

    def test_ignored_talk_is_not_asked_again(self):
        self.assertEqual(self.names("yeah I know right", reply("ignore", {}, 0.8)), ["ignore"])
        self.assertEqual(len(self.post.bodies), 1)

    def test_a_server_without_probabilities_works_as_before(self):
        self.assertEqual(self.names(self.TALK, reply(*self.MUSIC)), ["music"])

    def test_a_server_that_refuses_the_question_for_them_is_asked_without(self):
        self.assertEqual(self.names("play some guitar music", OSError("HTTP 400: b'logprobs'"), reply(*self.MUSIC)), ["music"])
        self.assertIn("logprobs", self.post.bodies[0])
        self.assertNotIn("logprobs", self.post.bodies[1])
        self.assertEqual(self.names("play some guitar music", reply(*self.MUSIC)), ["music"])        # and it is remembered
        self.assertNotIn("logprobs", self.post.bodies[0])

    def test_other_trouble_is_not_blamed_on_the_probabilities(self):
        for e in (OSError("HTTP 503: b'loading'"), TimeoutError()):
            with self.assertRaises(OSError):
                self.names("play some guitar music", e)
        with self.assertRaises(OSError):         # refused either way
            self.names("play some guitar music", OSError("HTTP 400: b''"), OSError("HTTP 400: b''"))
        self.assertFalse(B._no_logprobs)


if __name__ == "__main__":
    unittest.main()
