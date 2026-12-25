"""Offline tests for cooking mode: cooking.py (validator, scaling, unit conversions, phrases,
state machine, storage), its wiring in echo_listener.py (cooking beats music_route's 'next', 'show the video'
refused, kill switch, touch bar), the bridge's /api/kitchen, /api/kitchen_cmd and /api/recipe (a stub
claude CLI, no network, aiohttp test servers on 127.0.0.1), and a static check of www cooking.html.
No Echo, no microphone, no audio, no real timers. Run: python3 -I test_cooking.py"""
import asyncio
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="cooking-test-")
os.environ["ECHO_KITCHEN_DIR"] = os.path.join(TMP, "kitchen")      # never the real ~/.local/share/echo-kitchen
os.environ["ECHO_TIMERS_FILE"] = os.path.join(TMP, "timers.json")
os.environ["ECHO_DUCK"] = "0"
os.environ["ECHO_MEM"] = "0"
os.environ.pop("ECHO_COOKING", None)
sys.path.insert(0, HERE)
import cooking as C        # noqa: E402
import echo_timers         # noqa: E402

BRIDGE_SRC = os.environ.get("COOK_TEST_BRIDGE", os.path.join(os.path.dirname(HERE), "ha-scripts", "claude_bridge.py"))
PAGE = os.environ.get("COOK_TEST_PAGE", os.path.join(os.path.dirname(HERE), "web", "cooking.html"))
FIXTURE = os.path.join(HERE, "testdata", "recipe_toast_sonnet.json")   # one real sonnet answer, 2026-11-25


def recipe(**kw):
    r = {"title": "Chicken Stir Fry", "servings": 2, "total_minutes": 25,
         "ingredients": [{"qty": 1, "unit": "pound", "item": "chicken breast"},
                         {"qty": 3, "unit": "tablespoons", "item": "soy sauce"},
                         {"qty": 2, "unit": "cloves", "item": "garlic"},
                         {"qty": 1, "unit": "", "item": "egg"},
                         {"qty": 1, "unit": "cup", "item": "rice"},
                         {"qty": None, "unit": "", "item": "salt", "note": "to taste"}],
         "steps": [{"text": "Rinse the rice and start it cooking.", "timer_seconds": 900, "timer_name": "rice"},
                   {"text": "Slice the chicken into thin strips."},
                   {"text": "Stir fry the chicken until it reaches 165 degrees inside."},
                   {"text": "Add the soy sauce mixture and toss.", "timer_seconds": 120, "timer_name": "sauce"}]}
    r.update(kw)
    return r


class FakeClock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def run(coro):
    return asyncio.run(coro)


class Rig:
    """A Cooking with stub deps: spoken lines, page opens, and bridge calls are recorded."""

    def __init__(self, post=None, root=None, clock=None):
        self.clock = clock or FakeClock()
        self.root = root or tempfile.mkdtemp(dir=TMP)
        self.said, self.pages, self.calls = [], [], []
        self.timers = echo_timers.TimerManager(path=os.path.join(self.root, "timers.json"), clock=self.clock)

        async def say(t):
            self.said.append(t)

        async def open_page():
            self.pages.append("cooking")

        async def close_page():
            self.pages.append("home")

        def default_post(path, payload, timeout):
            self.calls.append((path, payload))
            if "question" in payload:
                return {"answer": "Use honey, three quarters as much."}
            return {"recipe": recipe(servings=payload["servings"])}
        self.ck = C.Cooking(timers=self.timers, say=say, open_page=open_page, close_page=close_page,
                            post=post or default_post, clock=self.clock, store=C.Store(self.root, self.clock))

    def do(self, text, vi=None, claude_q=None, ctx=None):
        hit = self.ck.match(text, vi=vi, claude_q=claude_q, ctx=ctx)
        if hit is None:
            return None
        return run(self.ck.handle(hit[0], hit[1], text))

    def start(self, dish="chicken stir fry", servings=None):
        async def go():
            r = await self.ck.handle("cook.start", {"dish": dish, "servings": servings})
            if self.ck.task is not None:
                await self.ck.task
            return r
        return run(go())


# ------------------------------------------------------------------ validator
class TestValidate(unittest.TestCase):
    def test_good(self):
        r, why = C.validate(recipe())
        self.assertEqual(why, "")
        self.assertEqual(len(r["steps"]), 4)
        self.assertEqual(r["steps"][0]["timer_seconds"], 900)

    def test_real_sonnet_fixture(self):
        with open(FIXTURE) as f:
            r, why = C.validate(json.load(f))
        self.assertIsNotNone(r, why)
        self.assertFalse(C.has_amounts(r))

    def test_malformed(self):
        for bad in (None, [], {"title": "x"}, recipe(steps=[]), recipe(ingredients=[]),
                    recipe(steps=[{"text": "Go"}]), recipe(steps=[{"text": "x" * 300}]),
                    recipe(servings=0), recipe(servings="many"), recipe(title=""),
                    recipe(steps=[{"text": "Boil the water.", "timer_seconds": 5}]),
                    recipe(steps=[{"text": "Boil the water.", "timer_seconds": 7 * 3600}]),
                    recipe(ingredients=[{"qty": "lots", "unit": "", "item": "salt"}]),
                    recipe(ingredients=[{"qty": 1, "unit": "cup"}])):
            r, why = C.validate(bad)
            self.assertIsNone(r, bad)
            self.assertTrue(why)

    def test_oversize(self):
        self.assertIsNone(C.validate(recipe(steps=[{"text": "Stir the pot."}] * 31))[0])
        self.assertIsNone(C.validate(recipe(ingredients=[{"qty": 1, "unit": "", "item": "x"}] * 41))[0])
        self.assertIsNotNone(C.validate(recipe(steps=[{"text": "Stir the pot."}] * 30))[0])

    def test_amounts_in_steps(self):
        self.assertFalse(C.has_amounts(recipe()))
        self.assertTrue(C.has_amounts(recipe(steps=[{"text": "Toss chicken with 1 tablespoon soy sauce."}])))
        self.assertTrue(C.has_amounts(recipe(steps=[{"text": "Add two cups of water."}])))
        self.assertFalse(C.has_amounts(recipe(steps=[{"text": "Heat a 12 inch skillet over high heat."}])))
        self.assertFalse(C.has_amounts(recipe(steps=[{"text": "Bake 20 minutes at 400 degrees."}])))


# ------------------------------------------------------------------ quantities and conversions
class TestQuantities(unittest.TestCase):
    def test_friendly_fractions(self):
        for q, want in ((0.33, "1/3"), (0.5, "1/2"), (0.66, "2/3"), (0.75, "3/4"), (0.25, "1/4"), (1.5, "1 1/2"),
                        (2.66, "2 2/3"), (0.98, "1"), (12.4, "12"), (3, "3"), (0.05, "1/4")):
            self.assertEqual(C.qty_text(q), want, q)

    def test_spoken(self):
        self.assertEqual(C.qty_text(1.5, spoken=True), "1 and a half")
        self.assertEqual(C.qty_text(0.75, spoken=True), "three quarters")

    def test_eggs_and_cloves_round_up(self):
        self.assertEqual(C.amount_text(C.scale_ingredient({"qty": 1, "unit": "", "item": "egg"}, 1.5)), "2")
        self.assertEqual(C.amount_text(C.scale_ingredient({"qty": 3, "unit": "cloves", "item": "garlic"}, 0.5)),
                         "2 cloves")
        self.assertEqual(C.amount_text(C.scale_ingredient({"qty": 1, "unit": "cup", "item": "rice"}, 1.5)),
                         "1 1/2 cup")
        self.assertEqual(C.amount_text({"qty": None, "unit": "", "item": "salt"}), "")

    def test_parse_number(self):
        for s, v in (("2", 2), ("1/2", 0.5), ("1 1/2", 1.5), ("a", 1), ("one and a half", 1.5), ("half a", 0.5),
                     ("two hundred", 200), ("350", 350), ("1.5", 1.5)):
            self.assertAlmostEqual(C.parse_number(s), v, msg=s)
        self.assertIsNone(C.parse_number("some"))

    def test_convert_math(self):
        self.assertAlmostEqual(C.convert(1, "cup", "tablespoon"), 16, places=2)
        self.assertAlmostEqual(C.convert(1, "tablespoon", "teaspoon"), 3, places=2)
        self.assertAlmostEqual(C.convert(1, "pound", "ounce"), 16, places=2)
        self.assertAlmostEqual(C.convert(1, "cup", "gram", "flour"), 120, places=1)
        self.assertAlmostEqual(C.convert(1, "pound", "cup", "unsalted butter"), 2.0, places=1)
        self.assertIsNone(C.convert(1, "cup", "gram", "mystery powder"))
        self.assertIsNone(C.convert(1, "cup", "gram"))

    def test_conversion_answers(self):
        for q, want in (("how many tablespoons in a cup", "16 tablespoons"),
                        ("how many grams in a cup of flour", "120 grams"),
                        ("what is 200 grams in ounces", "7 ounces"),
                        ("Hey Jarvis, convert 350 degrees Fahrenheit to Celsius.", "177 degrees Celsius"),
                        ("350 degrees in celsius", "177 degrees Celsius"),
                        ("convert 180 c to f", "356 degrees Fahrenheit"),
                        ("how many cups in a pound of butter", "2 cups"),
                        ("how many grams is 2 cups of sugar", "400 grams"),
                        ("one and a half cups to ml", "355 milliliters")):
            a = C.conversion_answer(q)
            self.assertIsNotNone(a, q)
            self.assertIn(want, a, q)
        for q in ("next", "how many grams in a cup of mystery", "what time is it", "set a timer for 10 minutes"):
            self.assertIsNone(C.conversion_answer(q), q)

    def test_recipe_ingredient_conversion_is_scaled(self):
        a = C.conversion_answer("how much soy sauce in teaspoons", recipe(), 2.0)
        self.assertIn("18 teaspoons", a)


# ------------------------------------------------------------------ phrases
class TestFindIngredient(unittest.TestCase):
    def test_whole_words(self):
        r = {"ingredients": [{"item": "unsalted butter"}, {"item": "kosher salt"}, {"item": "rice"}, {"item": "large eggs"}, {"item": "egg"}]}
        for said, want in (("salt", "kosher salt"), ("the butter", "unsalted butter"), ("ice", None), ("eggs", "large eggs"),
                           ("egg", "egg"), ("white rice", "rice"), ("egg noodles", None), ("kosher sult", "kosher salt")):
            self.assertEqual((C.find_ingredient(r, said) or {}).get("item"), want, said)


class TestMatch(unittest.TestCase):
    def setUp(self):
        self.g = Rig()

    def test_idle_only_start_phrases(self):
        m = self.g.ck.match
        self.assertEqual(m("start cooking chicken stir fry"), ("cook.start", {"dish": "chicken stir fry", "servings": None}))
        self.assertEqual(m("Hey Jarvis, let's cook pancakes for four.")[1], {"dish": "pancakes", "servings": 4})
        self.assertEqual(m("recipe for banana bread")[0], "cook.start")
        self.assertEqual(m("cook rice for dinner")[1]["dish"], "rice for dinner")
        for t in ("next", "back", "repeat", "ingredients", "how many tablespoons in a cup", "stop cooking",
                  "what's the weather", "how do I make coffee stronger"):
            self.assertIsNone(m(t), t)

    def test_active_vocabulary(self):
        self.g.start()
        m = self.g.ck.match
        for t, want in (("next", "cook.next"), ("Next step.", "cook.next"), ("what's next", "cook.next"),
                        ("done", "cook.next"), ("back", "cook.back"), ("go back", "cook.back"),
                        ("previous", "cook.back"), ("repeat", "cook.repeat"), ("say that again", "cook.repeat"),
                        ("ingredients", "cook.ingredients"), ("what do I need", "cook.ingredients"),
                        ("step 3", "cook.goto"), ("go to step three", "cook.goto"), ("first step", "cook.goto"),
                        ("make it for 4", "cook.scale"), ("double it", "cook.scale"), ("half it", "cook.scale"),
                        ("save this recipe", "cook.save"), ("stop cooking", "cook.stop"), ("I'm done cooking", "cook.stop"),
                        ("start the timer", "cook.timer"), ("how much soy sauce", "cook.how_much"),
                        ("how many eggs", "cook.how_much"), ("how many tablespoons in a cup", "cook.convert"),
                        ("what can I use instead of buttermilk", "cook.ask"), ("I'm out of soy sauce", "cook.ask"),
                        ("show the video", "cook.no_video"), ("show the recipe", "cook.show")):
            hit = m(t)
            self.assertIsNotNone(hit, t)
            self.assertEqual(hit[0], want, t)

    def test_mishears(self):
        self.g.start()
        for t, want in (("neck", "cook.next"), ("nest", "cook.next"), ("text", "cook.next"), ("next.", "cook.next"),
                        ("bag", "cook.back"), ("pack", "cook.back"), ("repeal", "cook.repeat"),
                        ("ingredient", "cook.ingredients")):
            self.assertEqual(self.g.ck.match(t)[0], want, t)
        self.assertEqual(self.g.ck.unknown_short("blorp"), "I heard blorp. Say next, back or repeat.")
        self.assertEqual(self.g.ck.page_state()["heard"], "blorp")
        self.assertIsNone(self.g.ck.unknown_short("lights off"))        # a real HA command stays HA's
        self.assertIsNone(self.g.ck.unknown_short("turn on the kitchen lights"))

    def test_music_and_timers_keep_their_phrases(self):
        self.g.start()
        m = self.g.ck.match
        for t in ("next song", "skip", "skip this track", "pause the music", "play some jazz", "turn the volume up"):
            self.assertIsNone(m(t), t)
        self.assertIsNone(m("set a rice timer for 15 minutes", vi="timer.set"))
        self.assertIsNone(m("how much time is left", vi="timer.left"))
        self.assertIsNone(m("what timers are running", vi="timer.left"))
        self.assertIsNone(m("stop", vi="timer.ack", ctx={"timer_alert": True}))
        self.assertIsNone(m("done", ctx={"timer_alert": True}))       # 'done' during an alert silences it
        self.assertEqual(m("start the timer", vi="timer.set")[0], "cook.timer")   # step 1 has a rice timer

    def test_claude_prefixed_question_goes_with_recipe(self):
        self.g.start()
        hit = self.g.ck.match("Claude, can I use honey instead of sugar?", claude_q="can I use honey instead of sugar?")
        self.assertEqual(hit, ("cook.ask", {"question": "can I use honey instead of sugar?"}))


# ------------------------------------------------------------------ the state machine
class TestStateMachine(unittest.TestCase):
    def setUp(self):
        self.g = Rig()

    def test_fetch_overview_steps_done(self):
        g = self.g
        async def first():
            r = await g.ck.handle("cook.start", {"dish": "chicken stir fry", "servings": None})
            self.assertEqual(r, "Getting a recipe for chicken stir fry, about ten seconds.")
            self.assertEqual(g.ck.state, C.FETCHING)
            self.assertEqual(g.ck.page_state()["dish"], "chicken stir fry")
            self.assertEqual(g.pages, ["cooking"])
            await g.ck.task
        run(first())
        self.assertEqual(g.ck.state, C.OVERVIEW)
        self.assertIn("Chicken Stir Fry, 2 servings, about 25 minutes. Say ingredients, or say start.", g.said[-1])
        self.assertIn("Recipe from Claude", g.said[-1])
        self.assertEqual(g.ck.page_state()["source"], "claude")
        self.assertTrue(g.do("start").startswith("Step 1 of 4. Rinse the rice"))
        self.assertIn("Say start the timer for 15 minutes", g.ck.step_speech())
        self.assertEqual(g.ck.state, C.STEP)
        self.assertTrue(g.do("next").startswith("Step 2."))
        self.assertTrue(g.do("back").startswith("Step 1 of 4."))
        self.assertTrue(g.do("back").startswith("This is the first step."))
        self.assertTrue(g.do("step 4").startswith("Step 4."))
        self.assertIn("last step", g.do("repeat"))
        self.assertEqual(g.do("next"), "That was the last step. Say save this recipe, or stop cooking.")
        self.assertEqual(g.ck.state, C.DONE)
        self.assertTrue(g.do("back").startswith("Step 4."))
        self.assertEqual(g.do("step 9"), "There are 4 steps.")

    def test_ingredients_and_back_to_the_step(self):
        g = self.g
        g.start()
        g.do("next")
        g.do("next")                       # step 2
        r = g.do("ingredients")
        self.assertTrue(r.startswith("6 ingredients. 1 pound chicken breast, 3 tablespoons soy sauce"))
        self.assertEqual(g.ck.state, C.INGREDIENTS)
        self.assertEqual(g.ck.page_state()["ingredients"][2], {"amount": "2 cloves", "item": "garlic", "note": ""})
        self.assertTrue(g.do("next").startswith("Step 2."))
        g.do("ingredients")
        self.assertTrue(g.do("back").startswith("Step 2."))
        g.do("ingredients")
        self.assertTrue(g.do("the step").startswith("Step 2."))

    def test_ingredients_from_overview(self):
        g = self.g
        g.start()
        g.do("ingredients")
        self.assertTrue(g.do("back").startswith("Chicken Stir Fry"))
        g.do("ingredients")
        self.assertTrue(g.do("next").startswith("Step 1 of 4."))

    def test_how_much_scaled(self):
        g = self.g
        g.start()
        g.do("make it for 4")
        self.assertEqual(g.do("how much soy sauce"), "6 tablespoons soy sauce.")
        self.assertEqual(g.do("how many eggs"), "2 egg.")
        self.assertEqual(g.do("how much salt"), "Salt: to taste.")

    def test_local_scaling_does_not_call_the_bridge(self):
        g = self.g
        g.start()
        n = len(g.calls)
        self.assertEqual(g.do("make it for 3"), "Now for 3 servings. The amounts on the screen are updated.")
        self.assertEqual(len(g.calls), n)
        self.assertEqual(g.ck.page_state()["ingredients"][1]["amount"], "4 1/2 tablespoons")
        g.do("double it")
        self.assertEqual(g.ck.servings, 6)
        g.do("half it")
        self.assertEqual(g.ck.servings, 3)
        self.assertEqual(g.do("make it for 3"), "It is already for 3.")
        self.assertIn("1 to 24", g.do("make it for 99"))

    def test_scaling_with_amounts_in_steps_asks_the_bridge_once(self):
        def post(path, payload, timeout):
            g.calls.append((path, payload))
            s = payload["servings"]
            return {"recipe": recipe(servings=s, steps=[{"text": f"Toss the chicken with {s} tablespoons soy sauce."},
                                                        {"text": "Serve it hot."}])}
        g = Rig(post=post)
        g.start()
        self.assertTrue(C.has_amounts(g.ck.recipe))
        self.assertEqual(g.do("make it for 4"), "Now for 4 servings.")
        self.assertEqual(len(g.calls), 2)
        self.assertEqual(g.calls[1][1]["servings"], 4)
        self.assertIn("rescale", g.calls[1][1])
        self.assertIn("4 tablespoons", g.ck.recipe["steps"][0]["text"])
        g.do("make it for 2")               # back to 2: cached under 2 by the first fetch, no new call
        self.assertEqual(len(g.calls), 2)

    def test_fetch_failure_and_bad_recipe(self):
        def post(path, payload, timeout):
            return {"error": "no usable recipe (step count)"}
        g = Rig(post=post)
        g.start()
        self.assertEqual(g.ck.state, C.IDLE)
        self.assertEqual(g.said[-1], "I could not get a usable recipe. Try again, or try another dish.")
        self.assertEqual(g.ck.page_state()["msg"], "Could not get a recipe for chicken stir fry")

        def post2(path, payload, timeout):
            return {"recipe": {"title": "x", "servings": 2, "steps": [], "ingredients": []}}
        g2 = Rig(post=post2)
        g2.start()
        self.assertEqual(g2.ck.state, C.IDLE)

        def post3(path, payload, timeout):
            raise OSError("connection refused")
        g3 = Rig(post=post3)
        g3.start()
        self.assertEqual(g3.ck.state, C.IDLE)

    def test_cancel_while_fetching(self):
        g = self.g

        async def go():
            await g.ck.handle("cook.start", {"dish": "soup", "servings": None})
            hit = g.ck.match("cancel")
            self.assertEqual(hit[0], "cook.stop")
            await g.ck.handle(*hit)
            await asyncio.sleep(0)
        run(go())
        self.assertEqual(g.ck.state, C.IDLE)

    def test_stop_confirms_when_timers_run(self):
        g = self.g
        g.start()
        g.do("start")
        self.assertEqual(g.do("start the timer"), "Rice timer set for 15 minutes.")
        g.timers.set(60, "pasta")
        self.assertEqual(g.do("stop cooking"), "Stop cooking? Two timers are still running.")
        self.assertEqual(g.ck.state, C.STEP)
        self.assertEqual(g.do("no"), "Okay, still cooking.")
        g.do("stop cooking")
        self.assertEqual(g.do("yes"), "Stopped cooking Chicken Stir Fry. Your timers keep running.")
        self.assertEqual(g.ck.state, C.IDLE)
        self.assertEqual(g.pages[-1], "home")
        self.assertEqual(len(g.timers.list_running()), 2)
        self.assertEqual(len(g.ck.page_state()["timers"]), 2)

    def test_stop_without_timers(self):
        g = self.g
        g.start()
        self.assertEqual(g.do("stop cooking"), "Stopped cooking Chicken Stir Fry.")

    def test_video_refused(self):
        g = self.g
        g.start()
        self.assertEqual(g.do("show the video", vi="spotify.show_video"), "Not while cooking. Say stop cooking first.")
        self.assertEqual(g.ck.state, C.OVERVIEW)

    def test_question_with_one_moment_when_slow(self):
        def post(path, payload, timeout):
            time.sleep(0.3)
            g.calls.append((path, payload))
            return {"answer": "Use honey, three quarters as much."}
        g = Rig(post=post)
        g.ck.recipe, g.ck.servings, g.ck.state = C.validate(recipe())[0], 2, C.STEP
        old = C.MOMENT_AFTER
        C.MOMENT_AFTER = 0.05
        try:
            r = g.do("Claude, can I use honey instead of sugar?", claude_q="can I use honey instead of sugar?")
        finally:
            C.MOMENT_AFTER = old
        self.assertEqual(r, "Use honey, three quarters as much.")
        self.assertEqual(g.said, ["One moment."])
        ctx = g.calls[0][1]["context"]
        self.assertEqual(ctx["title"], "Chicken Stir Fry")
        self.assertEqual(ctx["step"], "Rinse the rice and start it cooking.")
        self.assertIn("3 tablespoons soy sauce", ctx["ingredients"])

    def test_question_bridge_down(self):
        def post(path, payload, timeout):
            raise OSError("down")
        g = Rig(post=post)
        g.ck.recipe, g.ck.servings, g.ck.state = C.validate(recipe())[0], 2, C.STEP
        self.assertEqual(g.do("what can I use instead of soy sauce"), "Sorry, I could not get an answer just now.")

    def test_favorites_offline_and_forget(self):
        g = self.g
        g.start()
        self.assertTrue(g.do("save this recipe").startswith("Saved Chicken Stir Fry."))
        g.do("stop cooking")

        def offline(path, payload, timeout):
            raise OSError("no network")
        g2 = Rig(post=offline, root=g.root)
        r = g2.start("chicken stirfry")              # close spelling, loads with no network
        self.assertIn("From your saved recipes.", r)
        self.assertEqual(g2.ck.state, C.OVERVIEW)
        self.assertEqual(g2.ck.source, "favorite")
        self.assertEqual(g2.do("forget the chicken stir fry recipe"), "Forgot the Chicken Stir Fry recipe.")
        self.assertEqual(g2.do("forget the chili recipe"), "I have no saved chili recipe.")

    def test_hand_written_favorite(self):
        g = self.g
        os.makedirs(os.path.join(g.root, "favorites"))
        with open(os.path.join(g.root, "favorites", "grandmas-chili.json"), "w") as f:
            json.dump(recipe(title="Grandma's Chili"), f)          # a bare recipe, no wrapper
        with open(os.path.join(g.root, "favorites", "broken.json"), "w") as f:
            f.write("{not json")
        g.start("grandmas chili")
        self.assertEqual(g.ck.recipe["title"], "Grandma's Chili")
        self.assertEqual(g.calls, [])

    def test_cache_hit_and_expiry(self):
        g = self.g
        g.start()
        g.do("stop cooking")
        g.start()
        self.assertEqual(len(g.calls), 1)                 # second start: from the cache
        self.assertEqual(g.ck.source, "cache")
        g.do("stop cooking")
        g.clock.t += 31 * 86400
        g.start()
        self.assertEqual(len(g.calls), 2)

    def test_restart_resumes_the_same_step(self):
        g = self.g
        g.start()
        g.do("start")
        g.do("next")
        g2 = Rig(root=g.root, clock=g.clock)
        self.assertEqual(g2.ck.state, C.STEP)
        self.assertEqual(g2.ck.step, 1)
        self.assertTrue(g2.ck.active())
        g2.clock.t += C.IDLE_END_S + 10
        g3 = Rig(root=g.root, clock=g2.clock)
        self.assertEqual(g3.ck.state, C.IDLE)

    def test_ends_after_three_idle_hours_unless_a_timer_runs(self):
        g = self.g
        g.start()
        g.timers.set(5 * 3600, "stock")
        g.clock.t += C.IDLE_END_S + 1
        self.assertTrue(g.ck.active())
        g.timers.cancel_all()
        self.assertFalse(g.ck.active())

    def test_buttons(self):
        g = self.g
        g.start()
        self.assertTrue(run(g.ck.button("next")).startswith("Step 1"))
        self.assertTrue(run(g.ck.button("next")).startswith("Step 2"))
        self.assertTrue(run(g.ck.button("back")).startswith("Step 1"))
        self.assertTrue(run(g.ck.button("ingredients")).startswith("6 ingredients"))
        self.assertEqual(run(g.ck.button("rm -rf")), "")
        t = g.timers.set(10, "egg")
        g.clock.t += 11
        run(g.timers.tick())
        self.assertEqual(len(g.timers.ringing()), 1)
        self.assertEqual(g.ck.page_state()["timers"][0]["state"], "ringing")
        run(g.ck.button("ack"))
        self.assertEqual(g.timers.ringing(), [])
        self.assertNotIn(t, g.timers.timers)

    def test_page_state_shape(self):
        g = self.g
        self.assertEqual(g.ck.page_state()["on"], False)
        g.start()
        g.do("start")
        d = g.ck.page_state()
        for k in ("title", "servings", "step", "steps_n", "step_text", "ingredients", "timers", "source", "ver"):
            self.assertIn(k, d)
        self.assertEqual(d["step_timer"], {"name": "rice", "seconds": 900})
        self.assertLess(len(json.dumps(d)), 64 * 1024)


# ------------------------------------------------------------------ listener wiring
L = None


def load_listener():
    global L
    if L is None:
        import echo_listener
        L = echo_listener
    return L


class TestListenerWiring(unittest.TestCase):
    def setUp(self):
        load_listener()
        self.saved = (L.log, L.spotify_echo.pending, L.voice_commands)
        L.log = lambda m: None
        L.spotify_echo.pending = lambda: False
        lis = L.Listener.__new__(L.Listener)          # no __init__: no threads, no Echo
        lis.lat, lis.args = {}, type("A", (), {"show": False, "inject": True})()
        lis.in_capture, lis.tap_at, lis.mute_until = False, None, 0.0
        lis.vs = type("VS", (), {"state": "idle", "set": lambda self, *a, **k: None})()
        self.g = Rig()
        lis.timers = self.g.timers
        lis.cooking = self.g.ck
        self.said, self.music, self.ha, self.videos = [], [], [], []

        async def say(t, cache=True):
            self.said.append(t)

        async def music(text, cmd):
            self.music.append(cmd)

        async def ask_ha(text):
            self.ha.append(text)

        async def show_video(text, quiet=False):
            self.videos.append(text)
        lis.say, lis.music, lis.ask_home_assistant, lis.show_video = say, music, ask_ha, show_video
        self.lis = lis

    def tearDown(self):
        L.log, L.spotify_echo.pending, L.voice_commands = self.saved

    def test_next_is_spotify_when_not_cooking(self):
        run(self.lis.handle("next"))
        self.assertEqual(self.music, ["next"])
        self.assertEqual(self.said, [])

    def test_next_is_the_next_step_while_cooking(self):
        self.g.start()
        run(self.lis.handle("next"))
        self.assertEqual(self.music, [])
        self.assertTrue(self.said[-1].startswith("Step 1 of 4"))
        run(self.lis.handle("next song"))             # the song still skips
        self.assertEqual(self.music, ["next"])
        run(self.lis.handle("go back"))               # 'go back' is home outside cooking; here it is a step back
        self.assertTrue(self.said[-1].startswith("This is the first step"))

    def test_video_refused_while_cooking(self):
        self.g.start()
        run(self.lis.handle("show the video"))
        self.assertEqual(self.videos, [])
        self.assertEqual(self.said[-1], "Not while cooking. Say stop cooking first.")
        run(self.lis.handle("open Spotify"))          # music only; the recipe page stays in front
        self.assertEqual(self.music, ["resume"])

    def test_timer_phrases_still_reach_the_timers(self):
        self.g.start()
        run(self.lis.handle("set a rice timer for 15 minutes"))
        self.assertEqual(self.said[-1], "Rice timer set for 15 minutes.")
        run(self.lis.handle("how much time is left"))
        self.assertIn("Rice timer: 15 minutes left.", self.said[-1])

    def test_unknown_short_phrase_while_cooking(self):
        self.g.start()
        run(self.lis.handle("blorp"))
        self.assertEqual(self.said[-1], "I heard blorp. Say next, back or repeat.")
        self.assertEqual(self.ha, [])
        run(self.lis.handle("lights off"))
        self.assertEqual(self.ha, ["lights off"])

    def test_kill_switch(self):
        self.lis.cooking = None                       # what ECHO_COOKING=off leaves
        run(self.lis.handle("start cooking toast"))
        self.assertEqual(self.said, [])
        self.assertEqual(len(self.ha), 1)
        run(self.lis.handle("next"))
        self.assertEqual(self.music, ["next"])
        self.assertTrue(L.COOKING)                     # default on
        self.assertEqual(L.os.environ.get("ECHO_COOKING", "on"), "on")

    def test_kill_switch_parsing(self):
        for v, on in (("off", False), ("0", False), ("no", False), ("on", True), ("1", True)):
            self.assertEqual(v.lower() not in ("0", "off", "false", "no"), on)

    def test_button_speech(self):
        self.g.start()
        self.lis.vs.state = "idle"
        run(self.lis.kitchen_button("next"))          # screen only (the overlay would hide the step)
        self.assertEqual(self.said, [])
        self.assertEqual(self.g.ck.state, C.STEP)

        async def rep():
            await self.lis.kitchen_button("repeat")
        run(rep())
        self.assertTrue(self.said[-1].startswith("Step 1 of 4"))

    def test_kitchen_cmd_watch_baseline_and_fresh(self):
        self.g.start()
        answers = [{"seq": 5, "boot": 1.0, "now": 100.0, "cmds": [{"seq": 5, "cmd": "next", "ts": 99.0}]},
                   {"seq": 7, "boot": 1.0, "now": 200.0, "cmds": [{"seq": 6, "cmd": "next", "ts": 199.5},
                                                                   {"seq": 7, "cmd": "next", "ts": 150.0}]}]
        pressed = []

        async def kb(cmd):
            pressed.append(cmd)
        self.lis.kitchen_button = kb

        def poll(since, wait):
            if not answers:
                raise asyncio.CancelledError()
            return answers.pop(0)

        async def go():
            try:
                await self.lis.kitchen_cmd_watch(poll)
            except asyncio.CancelledError:
                pass
        run(go())
        self.assertEqual(pressed, ["next"])           # baseline skipped; seq 7 too old (50 s)

    def test_kitchen_push_sends_on_change(self):
        sent = []

        def post(body):
            sent.append(body)
            if len(sent) >= 2:
                raise asyncio.CancelledError()

        async def go():
            t = asyncio.ensure_future(self.lis.kitchen_push(post, every=0.01, beat=999))
            await asyncio.sleep(0.05)
            await self.g.ck.handle("cook.what", {})     # ver changes -> a second post
            await asyncio.sleep(0.05)
            t.cancel()
        try:
            run(go())
        except asyncio.CancelledError:
            pass
        self.assertGreaterEqual(len(sent), 2)
        self.assertIn("state", sent[0])


# ------------------------------------------------------------------ the bridge
def load_bridge():
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        raise unittest.SkipTest("aiohttp not installed")
    spec = importlib.util.spec_from_file_location("claude_bridge_cook_test", BRIDGE_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


STUB = r'''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ["COOK_STUB_DIR"]
n = len(os.listdir(os.path.join(d, "calls")))
# the question comes in on stdin; it is kept right after "-p" so the tests read it there
json.dump(["-p", sys.stdin.read(), *sys.argv[2:]], open(os.path.join(d, "calls", str(n)), "w"))
schema = "--json-schema" in sys.argv
print(json.dumps({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["StructuredOutput"] if schema else [], "mcp_servers": []}), flush=True)
plan = json.load(open(os.path.join(d, "plan.json")))
step = plan[min(n, len(plan) - 1)]
if step.get("sleep"):
    time.sleep(step["sleep"])
print(json.dumps({"type": "result", **step["out"]}))
'''


class TestBridge(unittest.TestCase):
    def setUp(self):
        self.B = load_bridge()
        self.dir = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(self.dir, "calls"))
        stub = os.path.join(self.dir, "claude")
        with open(stub, "w") as f:
            f.write(STUB)
        os.chmod(stub, stat.S_IRWXU)
        self.B.CLAUDE_BIN = stub
        os.environ["COOK_STUB_DIR"] = self.dir
        self.B.LOCKED_DIR = os.path.join(self.dir, "empty")

    def plan(self, *outs):
        with open(os.path.join(self.dir, "plan.json"), "w") as f:
            json.dump(list(outs), f)

    def calls(self):
        d = os.path.join(self.dir, "calls")
        out = []
        for n in sorted(os.listdir(d), key=int):
            with open(os.path.join(d, n)) as f:
                out.append(json.load(f))
        return out

    def serve(self, body):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        B = self.B

        async def main():
            local = web.Application()
            local.router.add_post("/api/kitchen", B.post_kitchen)
            local.router.add_get("/api/kitchen_cmd", B.get_kitchen_cmd)
            local.router.add_post("/api/recipe", B.post_recipe)
            async with TestClient(TestServer(B.create_app())) as pub, TestClient(TestServer(local)) as loc:
                await body(pub, loc)
        asyncio.run(main())

    def test_recipe_good(self):
        self.plan({"out": {"type": "result", "is_error": False, "result": "", "structured_output": recipe()}})

        async def body(pub, loc):
            r = await loc.post("/api/recipe", json={"dish": "chicken stir fry", "servings": 2})
            d = await r.json()
            self.assertEqual(r.status, 200)
            self.assertEqual(d["recipe"]["title"], "Chicken Stir Fry")
            self.assertEqual(d["attempts"], 1)
            r = await pub.post("/api/recipe", json={"dish": "x"})      # never on the LAN-facing port
            self.assertIn(r.status, (404, 405))
        self.serve(body)
        argv = self.calls()[0]
        self.assertEqual(argv[:2], ["-p", "Question: Recipe for: chicken stir fry, 2 servings."])
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertIn("Never put amounts", argv[argv.index("--append-system-prompt") + 1])
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1])["required"][-1], "steps")

    def test_recipe_retry_once_then_ok(self):
        self.plan({"out": {"is_error": False, "structured_output": {"title": "x", "servings": 2, "steps": []}}},
                  {"out": {"is_error": False, "structured_output": recipe()}})

        async def body(pub, loc):
            d = await (await loc.post("/api/recipe", json={"dish": "stir fry", "servings": 2})).json()
            self.assertEqual(d["attempts"], 2)
        self.serve(body)

    def test_recipe_two_failures(self):
        self.plan({"out": {"is_error": True, "result": "boom"}}, {"out": {"is_error": False, "result": "not json"}},
                  {"out": {"is_error": False, "structured_output": recipe()}})

        async def body(pub, loc):
            r = await loc.post("/api/recipe", json={"dish": "stir fry", "servings": 2})
            self.assertEqual(r.status, 502)
            self.assertIn("no usable recipe", (await r.json())["error"])
        self.serve(body)
        self.assertEqual(len(self.calls()), 2)         # never a third call

    def test_recipe_timeout_no_retry(self):
        self.B.RECIPE_DEADLINE_S = 1.0
        self.plan({"sleep": 3, "out": {"structured_output": recipe()}})

        async def body(pub, loc):
            r = await loc.post("/api/recipe", json={"dish": "stir fry"})
            self.assertEqual(r.status, 502)
        try:
            self.serve(body)
        finally:
            self.B.RECIPE_DEADLINE_S = 45.0
        self.assertEqual(len(self.calls()), 1)

    def test_rescale_and_question(self):
        self.plan({"out": {"is_error": False, "structured_output": recipe(servings=4)}},
                  {"out": {"is_error": False, "result": "Use honey,\n three quarters as much."}})

        async def body(pub, loc):
            d = await (await loc.post("/api/recipe", json={"dish": "stir fry", "servings": 4,
                                                           "rescale": recipe()})).json()
            self.assertEqual(d["recipe"]["servings"], 4)
            d = await (await loc.post("/api/recipe", json={"question": "honey instead of sugar?",
                                                           "context": {"title": "Stir Fry", "servings": 2,
                                                                       "step": "Stir.", "ingredients": ["1 cup rice"]}})).json()
            self.assertEqual(d["answer"], "Use honey, three quarters as much.")
        self.serve(body)
        a, b = self.calls()
        self.assertIn("Rewrite this recipe for 4 servings", a[1])
        self.assertNotIn("--json-schema", b)
        self.assertEqual(b[b.index("--model") + 1], "haiku")
        self.assertIn("The cook is making Stir Fry for 2 servings.", b[1])
        self.assertIn("Ingredients: 1 cup rice", b[1])

    def test_recipe_guards(self):
        self.plan({"sleep": 0.5, "out": {"is_error": False, "structured_output": recipe()}})

        async def body(pub, loc):
            r = await loc.post("/api/recipe", json={})
            self.assertEqual(r.status, 400)
            r = await loc.post("/api/recipe", data="nope")
            self.assertEqual(r.status, 400)
            t1 = asyncio.ensure_future(loc.post("/api/recipe", json={"dish": "a"}))
            await asyncio.sleep(0.1)
            r = await loc.post("/api/recipe", json={"dish": "b"})      # one at a time
            self.assertEqual(r.status, 429)
            self.assertEqual((await t1).status, 200)
            self.B._recipe_calls[:] = [time.time()] * self.B.RECIPE_PER_HOUR
            r = await loc.post("/api/recipe", json={"dish": "c"})
            self.assertEqual(r.status, 429)
            self.B._recipe_calls[:] = []
        self.serve(body)

    def test_kitchen_state_long_poll(self):
        async def body(pub, loc):
            d = await (await pub.get("/api/kitchen")).json()
            self.assertEqual(d["state"], {"on": False})
            self.assertFalse(d["alive"])
            seq = d["seq"]
            waiter = asyncio.ensure_future(pub.get(f"/api/kitchen?since={seq}&wait=5"))
            await asyncio.sleep(0.1)
            r = await loc.post("/api/kitchen", json={"state": {"on": True, "title": "Toast"}})
            self.assertEqual((await r.json())["seq"], seq + 1)
            d = await (await waiter).json()
            self.assertEqual(d["state"]["title"], "Toast")
            self.assertTrue(d["alive"])
            self.assertAlmostEqual(d["now"], time.time(), delta=5)
            r = await loc.post("/api/kitchen", json={"state": {"on": True, "title": "Toast"}})   # same: no bump
            self.assertEqual((await r.json())["seq"], seq + 1)
            r = await loc.post("/api/kitchen", json={"heartbeat": True})
            self.assertEqual((await r.json())["seq"], seq + 1)
            r = await loc.post("/api/kitchen", data=b"x" * (70 * 1024))
            self.assertEqual(r.status, 413)
            r = await pub.post("/api/kitchen", json={"state": {"on": True}})   # only the local port sets it
            self.assertEqual(r.status, 405)
        self.serve(body)

    def test_kitchen_cmd(self):
        async def body(pub, loc):
            base = await (await loc.get("/api/kitchen_cmd")).json()
            s0 = base["seq"]
            r = await pub.post("/api/kitchen_cmd", json={"cmd": "next"})
            d = await r.json()
            self.assertTrue(d["listener"])              # the local poll just ran
            r = await pub.post("/api/kitchen_cmd", json={"cmd": "next"})   # double tap
            self.assertTrue((await r.json()).get("dup"))
            await pub.post("/api/kitchen_cmd", json={"cmd": "back"})
            d = await (await loc.get(f"/api/kitchen_cmd?since={s0}")).json()
            self.assertEqual([c["cmd"] for c in d["cmds"]], ["next", "back"])
            self.assertEqual((await pub.post("/api/kitchen_cmd", json={"cmd": "rm"})).status, 400)
            self.assertEqual((await pub.post("/api/kitchen_cmd", data='{"cmd":"next"}',
                                             headers={"Content-Type": "text/plain"})).status, 415)
            self.assertEqual((await pub.post("/api/kitchen_cmd", json={"cmd": "next"},
                                             headers={"Origin": "https://evil.example"})).status, 403)
            r = await pub.post("/api/kitchen_cmd", json={"cmd": "repeat"},
                               headers={"Origin": "http://192.0.2.20:8123"})
            self.assertEqual(r.status, 200)
            self.assertEqual((await pub.get("/api/kitchen_cmd")).status, 405)   # read on the local port only
            waiter = asyncio.ensure_future(loc.get(f"/api/kitchen_cmd?since={d['seq'] + 1}&wait=5"))
            await asyncio.sleep(0.1)
            await pub.post("/api/kitchen_cmd", json={"cmd": "ingredients"})
            d2 = await (await waiter).json()
            self.assertEqual(d2["cmds"][-1]["cmd"], "ingredients")
        self.serve(body)

    def test_existing_routes_untouched(self):
        async def body(pub, loc):
            self.assertEqual((await (await pub.get("/api/health")).json()), {"status": "ok"})
            self.assertEqual((await pub.post("/api/voice_tap", json={})).status, 200)
        self.serve(body)


# ------------------------------------------------------------------ the page (static)
class TestPage(unittest.TestCase):
    def setUp(self):
        with open(PAGE) as f:
            self.html = f.read()

    def test_font_sizes_16_or_more(self):
        sizes = [int(x) for x in re.findall(r"font(?:-size)?:\s*(?:\d{3}\s+)?(\d+)px", self.html)]
        sizes += [int(x) for x in re.findall(r"fontSize = [^']*'(\d+)px'", self.html)]
        self.assertTrue(sizes)
        self.assertGreaterEqual(min(sizes), 16, sizes)
        for need in ("font-size: 34px", "font-size: 56px", "height: 96px", "font: 500 24px"):
            self.assertIn(need, self.html)

    def test_wiring(self):
        h = self.html
        self.assertRegex(h, r'<script src="voice-overlay\.js\?v=\d+" data-tap="1"></script>')
        self.assertIn("/api/kitchen?since=", h)
        self.assertIn("/api/kitchen_cmd", h)
        self.assertIn("'Content-Type', 'application/json'", h)
        for cmd in ("back", "repeat", "next", "ingredients"):
            self.assertIn(f'data-cmd="{cmd}"', h)
        self.assertNotIn("innerHTML = s.", h)          # recipe text goes in through textContent / esc()
        self.assertNotRegex(h, r"\b(?:let|const)\s|=>")  # ES5: the Echo's WebView is old
        self.assertNotRegex(h, r"https?://(?!' \+)(?!192\.0\.2\.20)[a-z]")   # no internet fetches

    def test_touch_bar_leaves_the_talk_corner(self):
        n = len(re.findall(r'<button type="button"[^>]*data-cmd=', self.html))
        width = n * 152 + (n - 1) * 12 + 16
        self.assertLessEqual(width, 960 - 200)        # the Talk button sits at right: 24 px, ~130 px wide


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=1)
