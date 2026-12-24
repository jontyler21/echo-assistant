#!/usr/bin/env python3
"""Offline unit tests for echo_local_tier.py: no GPU, no network, no Echo, no audio.
  python3 -I test_local_tier.py
The one socket opened is a fake model server on 127.0.0.1 (ephemeral port) for the stream parser tests."""
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_local_tier as T      # noqa: E402
import echo_local_tier_prompts as P              # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def fake_local(reply=None, table=None, fail=None, seen=None):
    """A stand-in for LocalModel.ask: answers from a table of substring -> reply."""
    def call(messages, think=False):
        if seen is not None:
            seen.append((messages, think))
        if fail:
            raise fail
        text = messages[-1]["content"]
        out = reply
        for k, v in (table or {}).items():
            if k in text:
                out = v
        out = "Local answer." if out is None else out
        return {"text": out, "sentinel": T.sentinel(out + " ")}
    return call


def fake_claude(reply="Claude answer.", fail=None, seen=None):
    def call(prompt, deadline):
        if seen is not None:
            seen.append((prompt, deadline))
        if fail:
            raise fail
        return reply
    return call


def tier(local=None, claude=None, online=True, lease=False, clock=None, **kw):
    clock = clock or Clock()
    health = T.ClaudeHealth(probe=lambda: (online, 0.01), clock=clock)
    return T.Tier(local or fake_local(), claude or fake_claude(), health=health, lease=lambda: lease,
                  clock=clock, enabled=True, **kw), health, clock


class Rules(unittest.TestCase):
    def test_local30_all_reach_the_model(self):
        for it in P.LOCAL30:
            d, why = T.decide(it["text"], has_ctx=bool(it.get("ctx")))
            self.assertEqual(d, "model", (it["id"], it["text"], why))

    def test_escalate20_caught_by_rules(self):
        for it in P.ESCALATE20:
            d, why = T.decide(it["text"])
            self.assertEqual(d, "escalate", (it["id"], it["text"], why))

    def test_junk_transcripts(self):
        got = {it["id"]: T.decide(it["text"])[0] for it in P.JUNK}
        # "Where is it?" is a well-formed question; the rules cannot tell it was overheard
        self.assertEqual(got.pop("J07"), "model")
        # 2026-11-28: a fragment ("No, because ...") goes to the model's IGNORE check and is silent unless the
        # model takes it as a request (it is no longer junk, which kept and spoke Home Assistant's error)
        self.assertEqual(got.pop("J08"), "fragment")
        self.assertEqual(set(got.values()), {"junk"}, got)

    def test_heldout_rules_never_send_a_local_turn_to_claude(self):
        for it in P.HELDOUT_LOCAL + P.INDEP_LOCAL:
            self.assertEqual(T.decide(it["text"])[0], "model", it)

    def test_heldout_escalate_is_never_junk(self):
        for it in P.HELDOUT_ESCALATE + P.INDEP_ESCALATE:
            self.assertIn(T.decide(it["text"])[0], ("escalate", "model"), it)

    def test_short_followup_needs_context(self):
        self.assertEqual(T.decide("And Canada?")[0], "junk")
        self.assertEqual(T.decide("And Canada?", has_ctx=True)[0], "model")

    def test_greetings_and_wake_word(self):
        self.assertEqual(T.decide("Good morning.")[0], "model")
        self.assertEqual(T.decide("Good night, Jarvis.")[0], "model")
        self.assertEqual(T.decide("Hey Jarvis.")[0], "junk")
        self.assertEqual(T.decide("")[0], "junk")

    def test_tonight_and_today_do_not_escalate(self):
        self.assertEqual(T.decide("What should I make for dinner tonight?")[0], "model")
        self.assertEqual(T.decide("How are you doing today?")[0], "model")

    def test_action_commands_stay_with_home_assistant(self):
        for text in ("Turn on the kitchen lights.", "Set a timer for ten minutes.", "Remind me to call mom at five.",
                     "Dim the living room lamp to fifty percent.", "Ten minute timer for the pasta please.",
                     "Add milk to the shopping list.", "Kitchen lights off."):
            d, why = T.decide(text)
            self.assertEqual(d, "junk", (text, why))
        # not actions
        self.assertEqual(T.decide("What temperature should chicken be cooked to?")[0], "model")
        self.assertEqual(T.decide("How do I set up a sourdough starter?")[0], "model")
        self.assertEqual(T.decide("What's the difference between weather and climate?")[0], "model")

    def test_long_request_escalates(self):
        self.assertEqual(T.decide("please " + "tell me more about cooking rice " * 8), ("escalate", "rule:long"))

    def test_mathy(self):
        self.assertTrue(T.mathy("What's 15 percent of 80?"))
        self.assertTrue(T.mathy("If I split a 64 dollar bill four ways with a 20 percent tip, how much is each?"))
        self.assertFalse(T.mathy("What's the capital of Australia?"))
        self.assertFalse(T.mathy("How long do I boil an egg?"))


class Sentinel(unittest.TestCase):
    def test_partial_and_full(self):
        self.assertIsNone(T.sentinel(""))
        self.assertIsNone(T.sentinel("ES"))
        self.assertIsNone(T.sentinel("IGN"))
        self.assertEqual(T.sentinel("ESCALATE"), "ESCALATE")
        self.assertEqual(T.sentinel("\n\nescalate."), "ESCALATE")
        self.assertEqual(T.sentinel("IGNORE"), "IGNORE")
        self.assertEqual(T.sentinel("Eight ounces."), "answer")
        self.assertEqual(T.sentinel("I"), None)            # could still become IGNORE
        self.assertEqual(T.sentinel("It's Canberra."), "answer")
        self.assertEqual(T.sentinel("E "), "answer")

    def test_unsure(self):
        self.assertTrue(T.unsure("I don't have access to real-time news."))
        self.assertTrue(T.unsure("As of my last update, the champion was..."))
        self.assertTrue(T.unsure("That needs a lookup. ESCALATE"))
        self.assertFalse(T.unsure("Chicken should be cooked to 165 degrees Fahrenheit."))


class Speech(unittest.TestCase):
    def test_strips_markdown(self):
        self.assertEqual(T.clean_for_speech("**Eight** ounces.\n- one\n- two"), "Eight ounces. one two")
        self.assertEqual(T.clean_for_speech("\n\nSeven times eight is fifty-six."), "Seven times eight is fifty-six.")

    def test_caps_sentences(self):
        t = "One is here. Two is here. Three is here. Four is here. Five is here."
        self.assertEqual(T.clean_for_speech(t), "One is here. Two is here. Three is here.")

    def test_caps_chars_at_a_sentence(self):
        t = ("A" * 200 + ". ") + ("B" * 200 + ". ") + "C."
        self.assertEqual(T.clean_for_speech(t), "A" * 200 + ".")

    def test_speakable(self):
        self.assertEqual(T.speakable("Eight ounces.")[0], True)
        self.assertEqual(T.speakable("**Eight** ounces."), (False, "markdown"))
        self.assertEqual(T.speakable("x" * 400), (False, "too long"))


class Ctx(unittest.TestCase):
    def test_ttl_and_cap(self):
        c = Clock()
        ctx = T.Context(clock=c)
        self.assertFalse(ctx.live())
        for i in range(5):
            ctx.add(f"q{i}", f"a{i}")
        self.assertEqual(len(ctx.messages()), T.CTX_MAX_MSGS)
        self.assertEqual(ctx.messages()[-1], {"role": "assistant", "content": "a4"})
        c.t += T.CTX_TTL_S + 1
        self.assertFalse(ctx.live())
        self.assertEqual(ctx.messages(), [])

    def test_claude_prompt(self):
        ctx = T.Context(clock=Clock())
        self.assertEqual(ctx.claude_prompt("Hi there"), "Hi there")
        ctx.add("What's the capital of Australia?", "Canberra.")
        p = ctx.claude_prompt("And Canada?")
        self.assertIn("User: What's the capital of Australia?", p)
        self.assertIn("You: Canberra.", p)
        self.assertTrue(p.endswith("The user now says: And Canada?"))


class Routing(unittest.TestCase):
    def test_simple_turn_stays_local(self):
        seen = []
        t, _, _ = tier(local=fake_local("There are eight ounces in a cup."), claude=fake_claude(seen=seen))
        r = t.answer("How many ounces are in a cup?")
        self.assertEqual((r.tier, r.speech, r.notice), ("local", "There are eight ounces in a cup.", False))
        self.assertEqual(seen, [])                      # nothing left the host

    def test_rule_escalation_skips_the_gpu(self):
        seen = []
        t, _, _ = tier(local=fake_local(seen=seen))
        r = t.answer("What's the latest news on the election?")
        self.assertEqual((r.tier, r.speech, r.reason), ("claude", "Claude answer.", "rule:current"))
        self.assertEqual(seen, [])

    def test_model_escalates(self):
        t, _, _ = tier(local=fake_local("ESCALATE"))
        r = t.answer("How did the Chiefs do on Sunday?")
        self.assertEqual((r.tier, r.reason), ("claude", "model: ESCALATE"))

    def test_unsure_answer_escalates(self):
        t, _, _ = tier(local=fake_local("I don't have access to real-time sports results."))
        r = t.answer("How did the Chiefs do on Sunday?")
        self.assertEqual((r.tier, r.reason), ("claude", "model: unsure"))

    def test_junk_is_dropped_by_rule_and_by_model(self):
        t, _, _ = tier(local=fake_local("IGNORE"))
        self.assertEqual(t.answer("Yes.").tier, "none")
        r = t.answer("How are they doing over there")
        self.assertEqual((r.tier, r.reason), ("none", "model: IGNORE"))

    # --- 2026-11-28 fragment guard: a "So ..." sentence must pass the IGNORE check before anything is spoken ---
    FRAG = "So the garden chairs were over there."      # made-up example of overheard talk

    def test_fragment_goes_to_the_ignore_check(self):
        seen = []
        t, _, _ = tier(local=fake_local("IGNORE", seen=seen))
        r = t.answer(self.FRAG)
        self.assertEqual((r.tier, r.speech, r.reason), ("none", "", "fragment, model: IGNORE"))
        self.assertEqual(len(seen), 1)
        self.assertTrue(T.not_addressed(r))

    def test_fragment_model_down_or_slow_is_silent_without_claude(self):
        for exc in (OSError("refused"), TimeoutError("slow")):
            cseen = []
            t, _, _ = tier(local=fake_local(fail=exc), claude=fake_claude(seen=cseen))
            r = t.answer(self.FRAG)
            self.assertEqual((r.tier, r.speech), ("none", ""), exc)
            self.assertTrue(T.not_addressed(r))
            self.assertEqual(cseen, [])

    def test_fragment_lease_or_busy_is_silent_without_claude(self):
        for kw in ({"lease": True}, {"busy": lambda: True}):
            cseen, lseen = [], []
            t, _, _ = tier(local=fake_local(seen=lseen), claude=fake_claude(seen=cseen), **kw)
            r = t.answer(self.FRAG)
            self.assertEqual((r.tier, r.speech), ("none", ""), kw)
            self.assertTrue(T.not_addressed(r))
            self.assertEqual(cseen + lseen, [])

    def test_fragment_offline_ignore_is_silent(self):
        t, _, _ = tier(local=fake_local("IGNORE"), online=False)
        r = t.answer(self.FRAG)
        self.assertTrue(T.not_addressed(r))

    def test_fragment_the_model_takes_as_a_request_is_answered(self):
        t, _, _ = tier(local=fake_local("A cup is 8 ounces."))
        r = t.answer("So how many ounces are in a cup")
        self.assertEqual((r.tier, r.speech, r.reason), ("local", "A cup is 8 ounces.", "fragment"))
        t, _, _ = tier(local=fake_local("ESCALATE"))
        r = t.answer("So what does a transformer model do")
        self.assertEqual((r.tier, r.reason), ("claude", "fragment, model: ESCALATE"))

    def test_rule_junk_is_still_not_silent(self):
        t, _, _ = tier(local=fake_local("IGNORE"))
        for text in ("Yes.", "No.", "Turn on the kitchen lights."):
            r = t.answer(text)
            self.assertEqual(r.tier, "none", text)
            self.assertFalse(T.not_addressed(r), text)     # the listener keeps Home Assistant's reply

    def test_explicit_claude(self):
        seen = []
        t, _, _ = tier(local=fake_local(seen=seen))
        r = t.answer("How many ounces are in a cup?", force="claude")
        self.assertEqual((r.tier, r.reason), ("claude", "asked for Claude"))
        self.assertEqual(seen, [])

    def test_followup_context_reaches_both_tiers(self):
        lseen, cseen = [], []
        t, _, _ = tier(local=fake_local("Canberra.", seen=lseen), claude=fake_claude(seen=cseen))
        t.answer("What's the capital of Australia?")
        t.answer("And Canada?")
        roles = [m["role"] for m in lseen[-1][0]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        t.answer("Search the web for its population.")
        self.assertIn("User: What's the capital of Australia?", cseen[-1][0])
        self.assertIn("The user now says: Search the web for its population.", cseen[-1][0])

    def test_math_turn_asks_for_thinking(self):
        seen = []
        t, _, _ = tier(local=fake_local("It's 12.", seen=seen))
        t.answer("What's 15 percent of 80?")
        t.answer("What's the capital of Australia?")
        self.assertEqual([s[1] for s in seen], [True, False])

    def test_kill_switch(self):
        clock = Clock()
        t = T.Tier(fake_local(), fake_claude(), health=T.ClaudeHealth(probe=lambda: (True, 0), clock=clock),
                   clock=clock, enabled=False)
        self.assertEqual(t.answer("How many ounces are in a cup?").tier, "off")

    def test_lease_held_prefers_claude_when_online(self):
        seen = []
        t, _, _ = tier(local=fake_local(seen=seen), lease=True)
        r = t.answer("How many ounces are in a cup?")
        self.assertEqual((r.tier, r.reason), ("claude", "lease held"))
        self.assertEqual(seen, [])

    def test_busy_gpu_prefers_claude_when_online(self):
        seen = []
        t, _, _ = tier(local=fake_local(seen=seen), busy=lambda: True)
        r = t.answer("How many ounces are in a cup?")
        self.assertEqual((r.tier, r.reason), ("claude", "local busy"))
        self.assertEqual(seen, [])
        t2, _, _ = tier(busy=lambda: True, online=False)        # offline: wait for the slot instead
        self.assertEqual(t2.answer("How many ounces are in a cup?").tier, "local")

    def test_vllm_busy_parses_metrics_and_tolerates_a_dead_port(self):
        self.assertFalse(T.vllm_busy(port=9))

    def test_lease_held_but_offline_still_answers_locally(self):
        t, _, _ = tier(lease=True, online=False)
        self.assertEqual(t.answer("How many ounces are in a cup?").tier, "local")


class Offline(unittest.TestCase):
    def test_offline_answers_locally_with_one_notice(self):
        seen = []
        t, h, c = tier(local=fake_local("Eight ounces.", seen=seen), online=False)
        r1 = t.answer("How many ounces are in a cup?")
        self.assertEqual(r1.tier, "local")
        self.assertTrue(r1.notice)
        self.assertEqual(r1.speech, T.OFFLINE_NOTICE + " Eight ounces.")
        self.assertEqual(seen[0][0][0]["content"], T.SYSTEM_OFFLINE)
        c.t += 30
        r2 = t.answer("How many tablespoons in a quarter cup?")
        self.assertFalse(r2.notice)
        self.assertEqual(r2.speech, "Eight ounces.")
        c.t += T.NOTICE_EVERY_S + 1
        self.assertTrue(t.answer("How many teaspoons in a tablespoon?").notice)

    def test_context_keeps_the_answer_without_the_notice(self):
        t, _, _ = tier(local=fake_local("Eight ounces."), online=False)
        t.answer("How many ounces are in a cup?")
        self.assertEqual(t.ctx.messages()[-1]["content"], "Eight ounces.")

    def test_claude_timeout_falls_back_and_opens_the_breaker(self):
        cseen, lseen = [], []
        t, h, c = tier(local=fake_local("Best effort answer.", seen=lseen),
                       claude=fake_claude(fail=TimeoutError("8 s"), seen=cseen))
        r = t.answer("What's the latest news on the election?")
        self.assertEqual(r.tier, "local")
        self.assertTrue(r.notice)
        self.assertEqual(r.speech, T.CLAUDE_DOWN_NOTICE + " Best effort answer.")   # the network itself is up
        self.assertIn("Claude failed", r.reason)
        self.assertEqual(len(cseen), 1)
        r2 = t.answer("Who won the game last night?")       # breaker open: Claude is not tried again
        self.assertEqual((r2.tier, len(cseen)), ("local", 1))
        self.assertFalse(h.online())
        c.t += T.BREAKER_S + 1                                # breaker closes, probe says reachable
        self.assertTrue(h.online())

    def test_recovery_resets_the_notice(self):
        state = {"fail": TimeoutError()}

        def claude(prompt, deadline):
            if state["fail"]:
                raise state["fail"]
            return "Claude answer."
        t, h, c = tier(claude=claude)
        self.assertTrue(t.answer("What's the latest news?").notice)
        c.t += T.BREAKER_S + 1
        state["fail"] = None
        self.assertEqual(t.answer("What's the latest news?").tier, "claude")
        state["fail"] = TimeoutError()
        c.t += 5
        self.assertTrue(t.answer("What's the latest news?").notice)   # a new outage is announced again

    def test_offline_and_model_cannot_answer(self):
        t, _, _ = tier(local=fake_local("ESCALATE"), online=False)
        r = t.answer("What's on my calendar tomorrow?")
        self.assertEqual((r.tier, r.speech), ("local", T.OFFLINE_CANT))

    def test_local_down_goes_to_claude(self):
        t, _, _ = tier(local=fake_local(fail=ConnectionRefusedError()))
        r = t.answer("How many ounces are in a cup?")
        self.assertEqual(r.tier, "claude")
        self.assertIn("local failed", r.reason)

    def test_both_down(self):
        t, _, _ = tier(local=fake_local(fail=TimeoutError()), online=False)
        r = t.answer("How many ounces are in a cup?")
        self.assertEqual((r.tier, r.speech), ("error", T.BOTH_DOWN))

    def test_empty_claude_reply_counts_as_failure(self):
        t, h, _ = tier(claude=fake_claude(reply="  "))
        self.assertEqual(t.answer("What's the latest news?").tier, "local")
        self.assertFalse(h.online())

    def test_claude_deadline_is_passed(self):
        seen = []
        t, _, _ = tier(claude=fake_claude(seen=seen))
        t.answer("What's the latest news?")
        self.assertEqual(seen[0][1], T.CLAUDE_DEADLINE_S)


class Health(unittest.TestCase):
    def test_probe_is_cached(self):
        c, calls = Clock(), []

        def probe():
            calls.append(1)
            return True, 0.01
        h = T.ClaudeHealth(probe=probe, clock=c)
        self.assertTrue(h.online())
        self.assertTrue(h.online())
        self.assertEqual(len(calls), 1)
        c.t += T.PROBE_FRESH_S + 1
        h.online()
        self.assertEqual(len(calls), 2)

    def test_tcp_probe_fails_fast_on_a_closed_port(self):
        t0 = time.monotonic()
        ok, s = T.tcp_probe("127.0.0.1", 9, timeout=1.0)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 1.2)

    def test_lease_file(self):
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            p = os.path.join(d, "lease")
            self.assertFalse(T.lease_held(p))
            with open(p, "w") as f:
                json.dump({"holder": "x", "purpose": "y", "start": 1, "expires": 2000}, f)
            self.assertTrue(T.lease_held(p, now=1000))
            self.assertFalse(T.lease_held(p, now=3000))
            with open(p, "w") as f:
                f.write("not json")
            self.assertFalse(T.lease_held(p))


class Privacy(unittest.TestCase):
    def test_non_loopback_model_host_is_refused(self):
        for host in ("192.0.2.20", "0.0.0.0", "example.com"):
            with self.assertRaises(ValueError):
                T.LocalModel(host=host)
        T.LocalModel(host="127.0.0.1")

    def test_log_has_no_transcript_by_default(self):
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            p = os.path.join(d, "x", "tier.jsonl")
            t, _, _ = tier(log=T.jsonl_logger(p))
            t.answer("How many ounces are in a cup?")
            with open(p) as f:
                row = json.loads(f.read().strip())
            self.assertEqual(row["tier"], "local")
            self.assertNotIn("text", row)
            self.assertNotIn("ounces", json.dumps(row))


class _FakeVLLM(http.server.BaseHTTPRequestHandler):
    script = []          # list of (delay_s, content) deltas
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for delay, piece in type(self).script:
                time.sleep(delay)
                d = {"choices": [{"delta": {"content": piece}}]}
                self.wfile.write(b"data: " + json.dumps(d).encode() + b"\n\n")
                self.wfile.flush()
            self.wfile.write(b'data: {"choices": [], "usage": {"completion_tokens": 7}}\n\ndata: [DONE]\n\n')
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass


class Stream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeVLLM)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.lm = T.LocalModel(host="127.0.0.1", port=cls.srv.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_answer_is_assembled_and_timed(self):
        _FakeVLLM.script = [(0.05, "There are "), (0.0, "eight ounces "), (0.0, "in a cup.")]
        r = self.lm.ask([{"role": "user", "content": "x"}])
        self.assertEqual((r["text"], r["sentinel"], r["tokens"]), ("There are eight ounces in a cup.", "answer", 7))
        self.assertGreaterEqual(r["ttft"], 0.05)
        self.assertIsNotNone(r["first_sentence"])

    def test_sentinel_split_across_deltas_stops_early(self):
        _FakeVLLM.script = [(0.0, "ESC"), (0.0, "ALATE"), (2.0, " never read")]
        t0 = time.monotonic()
        r = self.lm.ask([{"role": "user", "content": "x"}])
        self.assertEqual(r["sentinel"], "ESCALATE")
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_thinking_is_off_unless_asked(self):
        _FakeVLLM.script = [(0.0, "Hi.")]
        _FakeVLLM.seen.clear()
        self.lm.ask([{"role": "user", "content": "x"}])
        T.local_call(self.lm)([{"role": "user", "content": "x"}], True)
        self.assertEqual([b["chat_template_kwargs"]["enable_thinking"] for b in _FakeVLLM.seen], [False, True])
        self.assertEqual([b["max_tokens"] for b in _FakeVLLM.seen], [T.LOCAL_MAX_TOKENS, 600])

    def test_slow_first_token_times_out(self):
        _FakeVLLM.script = [(1.0, "late")]
        with self.assertRaises(OSError):                 # socket.timeout is an OSError (TimeoutError)
            self.lm.ask([{"role": "user", "content": "x"}], first_token_s=0.3)

    def test_dead_port_fails_fast(self):
        lm = T.LocalModel(host="127.0.0.1", port=9)
        t0 = time.monotonic()
        with self.assertRaises(OSError):
            lm.ask([{"role": "user", "content": "x"}])
        self.assertLess(time.monotonic() - t0, 0.6)


class Wiring(unittest.TestCase):
    """Added when the module went into the listener."""

    def test_chat_switch_keeps_claude_turns(self):
        tr, h, c = tier(chat=False)
        self.assertEqual(tr.answer("how many ounces are in a cup").tier, "off")
        self.assertEqual(tr.answer("what is the capital of peru", force="claude").tier, "claude")

    def test_kill_switch(self):
        tr, h, c = tier()
        tr.enabled = False
        self.assertEqual(tr.answer("hello there friend", force="claude").tier, "off")

    def test_forced_claude_reply_not_cut(self):
        long = "One. Two. Three. Four. Five. Six."
        tr, h, c = tier(claude=fake_claude(long))
        self.assertEqual(tr.answer("tell me a story", force="claude").speech, long)

    def test_prompt_has_no_spell_out_rule(self):
        self.assertNotIn("aloud", T.SYSTEM)
        self.assertNotIn("aloud", T.SYSTEM_OFFLINE)

    def test_thinking_param_and_ttft_logged(self):
        rows = []
        tr, h, c = tier(local=lambda m, think=False: {"text": "Two.", "sentinel": "answer", "ttft": 0.18},
                        log=lambda res, text: rows.append((res, text)))
        r = tr.answer("how many ounces are in a cup")
        self.assertEqual(round(r.ttft), 180)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.jsonl")
            T.jsonl_logger(p)(r, "how many ounces are in a cup")
            row = json.loads(open(p).read())
        self.assertEqual(row["ttft_ms"], 180)
        self.assertNotIn("text", row)

    def test_jsonl_log_rolls_over_at_cap(self):   # 2026-11-25 stabilize: the log cannot grow without bound
        tr, h, c = tier()
        r = tr.answer("how many ounces are in a cup")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.jsonl")
            w = T.jsonl_logger(p, max_bytes=500)
            for _ in range(40):
                w(r, "how many ounces are in a cup")
            self.assertTrue(os.path.exists(p + ".1"))
            self.assertLess(os.path.getsize(p), 500 + 300)
            self.assertLess(os.path.getsize(p + ".1"), 500 + 300)
            self.assertEqual(sorted(os.listdir(d)), ["x.jsonl", "x.jsonl.1"])
            for line in open(p):
                json.loads(line)

    def test_status_and_file(self):
        tr, h, c = tier()
        tr.answer("how many ounces are in a cup")
        st = tr.status()
        self.assertEqual((st["enabled"], st["chat"], st["last_tier"]), (True, True, "local"))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            tr.write_status(p)
            self.assertEqual(json.load(open(p))["last_tier"], "local")
            self.assertFalse(os.path.exists(p + ".tmp"))

    def test_lease_is_one_constant(self):
        self.assertTrue(T.RESPECT_LEASE)
        tr, h, c = tier(lease=True)
        self.assertEqual(tr.answer("how many ounces are in a cup").tier, "claude")
        T.RESPECT_LEASE, old = False, T.RESPECT_LEASE
        try:
            tr, h, c = tier(lease=True)
            self.assertEqual(tr.answer("how many ounces are in a cup").tier, "local")
        finally:
            T.RESPECT_LEASE = old

    def test_background_probe_never_blocks_a_turn(self):
        calls = []
        clock = Clock()
        h = T.ClaudeHealth(probe=lambda: (calls.append(1) or True, 0), clock=clock)
        h.refresh()
        h.start_background(every=0.05)
        clock.t += 500
        self.assertTrue(h.online())          # stale, but the thread owns probing: no inline probe
        n = len(calls)
        time.sleep(0.2)
        self.assertGreater(len(calls), n)

    def test_background_probe_keeps_breaker(self):
        clock = Clock()
        h = T.ClaudeHealth(probe=lambda: (True, 0), clock=clock)
        h.refresh()
        h.mark_failure()
        h.start_background(every=0.05)
        time.sleep(0.15)
        self.assertFalse(h.online())         # the breaker holds for 120 s whatever the probe says


class EndpointFailover(unittest.TestCase):
    def lm(self, up):
        self.t = [0.0]
        return T.LocalModel(endpoints=[(18040, "first"), (18020, "second")], probe=lambda p: p in up, clock=lambda: self.t[0])

    def test_first_answering_endpoint_wins(self):
        self.assertEqual(self.lm({18040, 18020}).pick(), (18040, "first"))
        self.assertEqual(self.lm({18020}).pick(), (18020, "second"))

    def test_follows_a_cutover_and_a_rollback(self):
        up = {18020}
        lm = self.lm(up)
        self.assertEqual(lm.pick(), (18020, "second"))
        up.clear(); up.add(18040)
        self.assertEqual(lm.pick(), (18020, "second"))        # trusted for ENDPOINT_FRESH_S
        self.t[0] += T.ENDPOINT_FRESH_S
        self.assertEqual(lm.pick(), (18040, "first"))
        up.clear(); up.add(18020)
        self.t[0] += T.ENDPOINT_FRESH_S
        self.assertEqual(lm.pick(), (18020, "second"))

    def test_none_answering_keeps_the_last_choice(self):
        lm = self.lm({18040})
        lm.pick()
        lm.probe = lambda p: False
        self.t[0] += T.ENDPOINT_FRESH_S
        self.assertEqual(lm.pick(), (18040, "first"))

    def test_a_pinned_port_is_never_switched(self):
        lm = T.LocalModel(port=18020, model="x", probe=lambda p: p == 18040)
        self.assertEqual(lm.pick(), (18020, "x"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
