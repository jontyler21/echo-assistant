"""Integration tests for the local model tier inside the listener: Listener.handle() Claude branch
(step 1), ask_home_assistant() on no_intent_match (step 2), context, log line, kill switches (step 3).
Model, Claude bridge and Home Assistant are stubs; no network, no GPU, no audio, no Echo.
Run: python3 -I test_local_tier_listener.py"""
import asyncio
import os
import sys
import time
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import echo_local_tier as T  # noqa: E402


class VS:
    state = "idle"

    def __init__(self):
        self.calls = []

    def set(self, state, **kw):
        self.state = state
        self.calls.append((state, kw.get("hint")))


class Args:
    show = False


def make(local_text="Local answer.", claude="Claude answer.", claude_exc=None, online=True, ha=("error", "no_intent_match", "Sorry, I couldn't understand that."),
         lease=False, chat=True, enabled=True):
    li = L.Listener.__new__(L.Listener)
    li.vs, li.lat, li.args = VS(), {}, Args()
    li.said = []
    seen = {"claude": [], "local": [], "http": []}

    async def say(text, cache=True):
        li.said.append((text, cache))
    li.say = say

    class HA:
        def ask(self, text):
            return ha
    li.ha = HA()

    def local(messages, think=False):
        seen["local"].append((messages, think))
        return {"text": local_text, "sentinel": T.sentinel(local_text + " "), "ttft": 0.2}

    def bridge(prompt, deadline):
        seen["claude"].append((prompt, deadline))
        if claude_exc:
            raise claude_exc
        return claude
    h = T.ClaudeHealth(probe=lambda: (online, 0.0))
    li.tier = T.Tier(local, bridge, health=h, lease=lambda: lease, enabled=enabled, chat=chat)
    # the listener's other http_json users must not run
    return li, seen


def run(coro):
    return asyncio.run(coro)


class Step1(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self._log, L.log = L.log, lambda m: self.logs.append(m)

    def tearDown(self):
        L.log = self._log

    def test_claude_up_uses_claude_with_8s_deadline(self):
        li, seen = make()
        run(li.handle("Claude, why is the sky blue"))
        self.assertEqual(li.said, [("Claude answer.", False)])
        self.assertEqual(seen["claude"][0][1], 8.0)
        self.assertEqual(seen["local"], [])

    def test_outage_local_with_notice_once(self):
        li, seen = make(claude_exc=OSError("down"))
        run(li.handle("Claude, why is the sky blue"))
        self.assertTrue(li.said[0][0].startswith("Claude isn't answering, so I'm using my local brain."))
        run(li.handle("Claude, how many ounces in a cup"))      # breaker open: no Claude call, no second notice
        self.assertEqual(len(seen["claude"]), 1)
        self.assertEqual(li.said[1][0], "Local answer.")

    def test_offline_notice_text(self):
        li, seen = make(online=False)
        run(li.handle("Claude, why is the sky blue"))
        self.assertEqual(li.said[0][0], "I'm offline, so I'm using my local brain. Local answer.")
        self.assertEqual(seen["claude"], [])

    def test_both_down_says_sorry(self):
        li, seen = make(online=False)
        li.tier.local = lambda m, think=False: (_ for _ in ()).throw(OSError("refused"))
        run(li.handle("Claude, why is the sky blue"))
        self.assertEqual(li.said[0][0], T.BOTH_DOWN)
        self.assertEqual(li.vs.state, "error")

    def test_kill_switch_is_todays_bridge_call(self):
        li, seen = make(enabled=False)
        calls = []
        orig = L.http_json
        L.http_json = lambda path, payload, timeout, raw=False: calls.append((path, payload, timeout)) or {"result": "Old path."}
        try:
            run(li.handle("Claude, why is the sky blue"))
        finally:
            L.http_json = orig
        self.assertEqual(calls, [("/api/command", {"prompt": "why is the sky blue", "voice": True}, 120)])
        self.assertEqual(li.said, [("Old path.", False)])
        self.assertEqual(seen["claude"] + seen["local"], [])

    def test_no_tier_object_is_todays_path(self):
        li, seen = make()
        li.tier = None
        L_tier, L.LOCAL_TIER = L.LOCAL_TIER, False
        orig = L.http_json
        L.http_json = lambda *a, **k: {"result": "Old path."}
        try:
            run(li.handle("Claude, hello there"))
        finally:
            L.LOCAL_TIER, L.http_json = L_tier, orig
        self.assertEqual(li.said, [("Old path.", False)])

    def test_log_line_has_tier_reason_times_not_speech(self):
        li, _ = make(claude_exc=OSError("down"))
        run(li.handle("Claude, my secret question about banking"))
        line = [m for m in self.logs if m.startswith("local tier:")][0]
        for key in ("tier=local", "reason=", "first_token_ms=", "total_ms="):
            self.assertIn(key, line)
        self.assertNotIn("banking", line)


class Step2(unittest.TestCase):
    def setUp(self):
        self._log, L.log = L.log, lambda m: None

    def tearDown(self):
        L.log = self._log

    def test_unmatched_question_answered_locally_not_cached(self):
        li, seen = make(local_text="8 ounces.")
        run(li.handle("how many ounces are in a cup"))
        self.assertEqual(li.said, [("8 ounces.", False)])
        self.assertEqual(seen["local"][0][1], False)                       # thinking off for a plain question
        self.assertEqual(seen["claude"], [])

    def test_other_ha_errors_keep_ha_reply(self):
        li, seen = make(ha=("error", "unknown", "Sorry, something broke."))
        run(li.handle("how many ounces are in a cup"))
        self.assertEqual(li.said, [("Sorry, something broke.", True)])
        self.assertEqual(seen["local"], [])

    def test_ha_handled_command_untouched(self):
        li, seen = make(ha=("action_done", "", "Turned on the light."))
        run(li.handle("turn on the kitchen light"))
        self.assertEqual(li.said, [("Turned on the light.", True)])
        self.assertEqual(seen["local"] + seen["claude"], [])

    def test_junk_keeps_ha_reply(self):
        li, seen = make()
        run(li.handle("with these"))
        self.assertEqual(li.said, [("Sorry, I couldn't understand that.", True)])
        self.assertEqual(seen["local"], [])

    def test_device_command_keeps_ha_reply(self):
        li, seen = make()
        run(li.handle("set a timer for ten minutes please now"))   # (timers intent may take it first; either way no model)
        self.assertEqual(seen["local"], [])

    def test_ignore_is_silent(self):   # 2026-11-25 stabilize: overheard talk the model calls IGNORE gets no reply
        li, seen = make(local_text="IGNORE")
        run(li.handle("how are they doing over there"))
        self.assertEqual(li.said, [])
        self.assertEqual(li.vs.state, "idle")

    # --- 2026-11-25 stabilize: no_valid_targets (HA matched a template, no device) also goes to the tier ---
    NVT = ("error", "no_valid_targets", "Sorry, I am not aware of any area called the NFC North")

    def test_tv_chatter_no_valid_targets_silent(self):
        li, seen = make(local_text="IGNORE", ha=self.NVT)
        run(li.handle("The winner of the game will take over first place in the NFC North."))
        self.assertEqual(li.said, [])
        self.assertEqual(len(seen["local"]), 1)

    def test_question_no_valid_targets_answered(self):
        li, seen = make(local_text="It is about 29,000 feet.", ha=self.NVT)
        run(li.handle("how tall is the highest mountain in the area"))
        self.assertEqual(li.said, [("It is about 29,000 feet.", False)])
        self.assertEqual(li.lat.get("answer"), "local")

    def test_device_command_no_valid_targets_keeps_ha_reply(self):
        nvt = ("error", "no_valid_targets", "Sorry, I am not aware of any device called kitchen light")
        li, seen = make(local_text="IGNORE", ha=nvt)
        run(li.handle("turn off the kitchen light"))
        self.assertEqual(li.said, [(nvt[2], True)])
        self.assertEqual(seen["local"] + seen["claude"], [])

    def test_short_no_valid_targets_keeps_ha_reply(self):
        li, seen = make(ha=self.NVT)
        run(li.handle("garage light"))
        self.assertEqual(li.said, [(self.NVT[2], True)])
        self.assertEqual(seen["local"], [])

    def test_failed_to_handle_keeps_ha_reply(self):   # HA understood and failed to act: never hidden
        fth = ("error", "failed_to_handle", "Sorry, there was an error turning off the light")
        li, seen = make(local_text="IGNORE", ha=fth)
        run(li.handle("kill the lights in the kitchen please"))
        self.assertEqual(li.said, [(fth[2], True)])
        self.assertEqual(seen["local"] + seen["claude"], [])

    def test_no_valid_targets_kill_switch_keeps_ha_reply(self):
        li, seen = make(local_text="IGNORE", ha=self.NVT, enabled=False)
        run(li.handle("The winner of the game will take over first place in the NFC North."))
        self.assertEqual(li.said, [(self.NVT[2], True)])

    def test_no_valid_targets_chat_off_keeps_ha_reply(self):
        li, seen = make(local_text="IGNORE", ha=self.NVT, chat=False)
        run(li.handle("The winner of the game will take over first place in the NFC North."))
        self.assertEqual(li.said, [(self.NVT[2], True)])

    def test_tier_module_missing_keeps_ha_reply(self):
        li, seen = make(local_text="IGNORE", ha=self.NVT)
        li.tier = None
        saved = (L.echo_local_tier, L.LOCAL_TIER)
        L.echo_local_tier, L.LOCAL_TIER = None, False
        try:
            run(li.handle("The winner of the game will take over first place in the NFC North."))
        finally:
            L.echo_local_tier, L.LOCAL_TIER = saved
        self.assertEqual(li.said, [(self.NVT[2], True)])

    def test_escalate_goes_to_claude(self):
        li, seen = make(local_text="ESCALATE", claude="Claude says hi.")
        run(li.handle("who won the game last night"))      # rule: escalate without the GPU (a "news on X" phrase is now the web lookup, echo_lookup)
        self.assertEqual(li.said, [("Claude says hi.", False)])
        self.assertEqual(seen["local"], [])

    def test_model_escalate_goes_to_claude(self):
        li, seen = make(local_text="ESCALATE", claude="Claude says hi.")
        run(li.handle("how does a transformer model really work"))
        self.assertEqual(li.said, [("Claude says hi.", False)])

    def test_lease_held_prefers_claude(self):
        li, seen = make(lease=True)
        run(li.handle("how many ounces are in a cup"))
        self.assertEqual(li.said, [("Claude answer.", False)])
        self.assertEqual(seen["local"], [])

    def test_chat_switch_off_keeps_ha_reply_but_claude_turns_still_fall_back(self):
        li, seen = make(chat=False, claude_exc=OSError("x"))
        run(li.handle("how many ounces are in a cup"))
        self.assertEqual(li.said, [("Sorry, I couldn't understand that.", True)])
        run(li.handle("Claude, hello there"))
        self.assertTrue(li.said[-1][0].endswith("Local answer."))

    def test_kill_switch_ha_reply_exactly(self):
        li, seen = make(enabled=False)
        run(li.handle("how many ounces are in a cup"))
        self.assertEqual(li.said, [("Sorry, I couldn't understand that.", True)])

    def test_arithmetic_thinks(self):
        li, seen = make(local_text="19.20 dollars.")
        run(li.handle("split 115 dollars four ways with a tip percent"))
        self.assertTrue(seen["local"][0][1])


class FragmentGuard(unittest.TestCase):
    """Two made-up examples of overheard talk:
    FRAG_A: a misheard half-sentence the local model answered; FRAG_B: a "So ..." sentence ruled a fragment, which
    skipped the IGNORE check and spoke Home Assistant's no-match reply into the room."""
    FRAG_A = "Would you call that green?"
    FRAG_B = "So the garden chairs were over there and outside."

    def setUp(self):
        self.logs = []
        self._log, L.log = L.log, lambda m: self.logs.append(m)

    def tearDown(self):
        L.log = self._log

    def test_fragment_ignore_is_silent(self):
        li, seen = make(local_text="IGNORE")
        run(li.handle(self.FRAG_B))
        self.assertEqual(li.said, [])
        self.assertEqual(len(seen["local"]), 1)          # the IGNORE check ran
        self.assertEqual(li.vs.state, "idle")
        self.assertTrue(str(li.lat.get("route")).endswith(":ignored"))

    def test_fragment_model_down_is_silent(self):
        li, seen = make()
        li.tier.local = lambda m, think=False: (_ for _ in ()).throw(TimeoutError("slow"))
        run(li.handle(self.FRAG_B))
        self.assertEqual(li.said, [])
        self.assertEqual(seen["claude"], [])

    def test_fragment_no_valid_targets_also_silent(self):
        li, seen = make(local_text="IGNORE", ha=Step2.NVT)
        run(li.handle(self.FRAG_B))
        self.assertEqual(li.said, [])

    def test_fragment_lease_held_is_silent(self):
        li, seen = make(lease=True)
        run(li.handle(self.FRAG_B))
        self.assertEqual(li.said, [])
        self.assertEqual(seen["claude"] + seen["local"], [])

    def test_misheard_ignore_is_silent(self):
        li, seen = make(local_text="IGNORE")
        run(li.handle(self.FRAG_A))
        self.assertEqual(li.said, [])

    def test_fragment_kill_switch_keeps_old_reply(self):   # ECHO_LOCAL_TIER=off: exactly today's behaviour
        li, seen = make(local_text="IGNORE", enabled=False)
        run(li.handle(self.FRAG_B))
        self.assertEqual(li.said, [("Sorry, I couldn't understand that.", True)])

    def test_short_wake_addressed_turn_keeps_ha_reply(self):   # "Jarvis ... yes" with nothing pending: as before
        for text in ("yes", "no", "with these"):
            li, seen = make(local_text="IGNORE")
            run(li.handle(text))
            self.assertEqual(li.said, [("Sorry, I couldn't understand that.", True)], text)
            self.assertEqual(seen["local"], [], text)

    def test_transcript_not_in_log_lines(self):
        li, seen = make(local_text="IGNORE")
        run(li.handle(self.FRAG_B))
        self.assertFalse([m for m in self.logs if "chairs" in m and m.startswith(("local tier", "not addressed"))])


class Step3(unittest.TestCase):
    def setUp(self):
        self._log, L.log = L.log, lambda m: None

    def tearDown(self):
        L.log = self._log

    def test_context_shared_by_both_tiers(self):
        li, seen = make(local_text="8 ounces.")
        run(li.handle("how many ounces are in a cup"))
        run(li.handle("Claude, and in a pint"))
        prompt = seen["claude"][0][0]
        self.assertIn("how many ounces are in a cup", prompt)
        self.assertIn("8 ounces.", prompt)
        self.assertTrue(prompt.endswith("and in a pint"))
        run(li.handle("and in a quart"))                              # local sees Claude's answer too
        msgs = seen["local"][-1][0]
        self.assertIn("Claude answer.", [m["content"] for m in msgs])
        self.assertLessEqual(len([m for m in msgs if m["role"] != "system"]), 7)

    def test_context_expires_after_5_minutes(self):
        li, seen = make()
        now = [1000.0]
        li.tier.ctx.clock = lambda: now[0]
        run(li.handle("how many ounces are in a cup"))
        now[0] += 301
        run(li.handle("Claude, hello there"))
        self.assertEqual(seen["claude"][0][0], "hello there")

    def test_status_after_turn(self):
        li, _ = make()
        run(li.handle("how many ounces are in a cup"))
        st = li.tier.status()
        self.assertEqual((st["last_tier"], st["enabled"], st["claude_up"]), ("local", True, True))

    def test_latency_line_has_local_stage(self):
        li, _ = make()
        run(li.handle("how many ounces are in a cup"))
        self.assertIn("local_ms", li.lat)
        out = []
        L.log = lambda m: out.append(m)
        li.log_latency()
        self.assertTrue(any("local " in m for m in out))

    def test_jsonl_log_row_no_text(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "l.jsonl")
            li, _ = make()
            li.tier.log = T.jsonl_logger(p)
            run(li.handle("how many ounces are in a cup"))
            with open(p) as f:
                row = json.loads(f.read())
        self.assertEqual(row["tier"], "local")
        self.assertIn("ttft_ms", row)
        self.assertNotIn("ounces", json.dumps(row))


    def test_env_kill_switch_at_import(self):
        import subprocess
        code = ("import os,sys;os.environ.update(ECHO_MEM='0',ECHO_DUCK='0');sys.path.insert(0,'.');"
                "import echo_listener as L;l=L.Listener.__new__(L.Listener);print(L.LOCAL_TIER, l.local_tier())")
        for val, want in (("off", "False None"), ("on", "True")):
            env = dict(os.environ, ECHO_LOCAL_TIER=val)
            out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env,
                                 cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60).stdout.strip().splitlines()[-1]
            self.assertTrue(out.startswith(want), out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
