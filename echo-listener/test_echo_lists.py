#!/usr/bin/env python3
"""Tests for echo_lists.py (S7 shopping list, S9 scenes). Run: python3 test_echo_lists.py  (fake HA, no network beyond localhost)"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import echo_lists as el  # noqa: E402


class FakeHA:
    def __init__(self, items=(), light="off"):
        self.items = list(items)
        self.done = []
        self.calls = []
        self.light = light

    def service(self, domain, service, data, response=False):
        self.calls.append((domain, service, data))
        if (domain, service) == ("todo", "get_items"):
            src = self.done if data.get("status") == "completed" else self.items
            return {"service_response": {el.ENTITY: {"items": [{"summary": s} for s in src]}}}
        if (domain, service) == ("todo", "add_item"):
            self.items.append(data["item"])
        if (domain, service) == ("todo", "remove_item"):
            for s in data["item"]:
                if s in self.items:
                    self.items.remove(s)
                if s in self.done:
                    self.done.remove(s)
        return []

    def state(self, entity):
        return {"state": self.light}


class TestMatch(unittest.TestCase):
    def test_list(self):
        c = {"add milk and eggs to the shopping list": ("list.add", ["milk", "eggs"]),
             "Add milk, eggs and bread to my shopping list.": ("list.add", ["milk", "eggs", "bread"]),
             "put bananas on the list": ("list.add", ["bananas"]),
             "what's on my shopping list": ("list.show", None), "what is on the shopping list?": ("list.show", None),
             "read me my shopping list": ("list.show", None),
             "remove milk": ("list.remove", ["milk"]), "remove milk from the shopping list": ("list.remove", ["milk"]),
             "take eggs off my shopping list": ("list.remove", ["eggs"]),
             "clear the shopping list": ("list.clear", None), "empty my shopping list": ("list.clear", None)}
        for t, (i, items) in c.items():
            got = el.match_list(t)
            self.assertEqual(got[0], i, t)
            if items:
                self.assertEqual(got[1]["items"], items, t)

    def test_not_lists(self):
        for t in ["cancel the timer", "remove all timers", "remove the reminder", "set a timer for 10 minutes", "add a timer to the list",
                  "play some music", "what is on the calendar", "remind me to buy milk at 5"]:
            self.assertIsNone(el.match_list(t)[0], t)

    def test_scenes(self):
        c = {"good night": "good night", "Goodnight.": "good night", "activate good night": "good night",
             "movie mode": "movie mode", "activate movie mode": "movie mode", "bright lights": "bright lights",
             "cooking lights": "bright lights"}
        for t, k in c.items():
            self.assertEqual(el.match_scene(t), ("scene.run", {"scene": k}), t)
        for t in ["good morning", "turn off the light", "play the movie", "what is on tonight"]:
            self.assertIsNone(el.match_scene(t)[0], t)


class TestLists(unittest.TestCase):
    def test_add_show_remove_clear(self):
        ha = FakeHA()
        L = el.Lists(ha)
        self.assertEqual(L.handle(*el.match_list("add milk and eggs to the shopping list")), "Added milk and eggs to the shopping list.")
        self.assertEqual(ha.items, ["milk", "eggs"])
        self.assertEqual(L.handle(*el.match_list("what's on my shopping list")), "Your shopping list has 2 items: milk and eggs.")
        self.assertIn("already on", L.handle(*el.match_list("add milk to the shopping list")))
        self.assertEqual(L.handle(*el.match_list("remove milk")), "Removed milk.")
        self.assertEqual(ha.items, ["eggs"])
        self.assertEqual(L.handle(*el.match_list("remove the car wash from the shopping list")), "I did not find car wash on the shopping list.")
        self.assertIsNone(L.handle(*el.match_list("remove the garage door")))      # bare + not on the list: not ours
        ha.items += ["a", "b"]
        ha.done = ["old"]
        self.assertEqual(L.handle(*el.match_list("clear the shopping list")), "Shopping list cleared. 3 items removed.")
        self.assertEqual((ha.items, ha.done), ([], []))
        self.assertEqual(L.handle(*el.match_list("what's on my shopping list")), "Your shopping list is empty.")

    def test_reads_at_most_six(self):
        ha = FakeHA([f"item{i}" for i in range(9)])
        out = el.Lists(ha).handle("list.show", {})
        self.assertEqual(out, "Your shopping list has 9 items: item0, item1, item2, item3, item4, item5, and 3 more.")

    def test_plural_and_partial_remove(self):
        ha = FakeHA(["eggs", "whole milk"])
        L = el.Lists(ha)
        self.assertEqual(L.handle("list.remove", {"items": ["egg"]}), "Removed eggs.")
        self.assertEqual(L.handle("list.remove", {"items": ["milk"]}), "Removed whole milk.")

    def test_no_light_set_up_is_said_and_nothing_is_called(self):
        self.assertEqual(el.LIGHT, "")
        for k in el.SCENES:
            ha = FakeHA(light="off")
            self.assertIn("No light is set up", el.Lists(ha).scene(k))
            self.assertEqual(ha.calls, [])

    def test_light_requests(self):
        for t in ("turn on the light", "turn off the kitchen lights", "lights off", "dim the lamp", "kitchen lights on", "Lights out.", "set the lights to blue", "switch the lamp off please"):
            self.assertTrue(el.light_request(t), t)
        for t in ("is there light rain today", "the traffic light on main street", "play blinded by the light", "dim the screen", "set the thermostat to 70", "turn off the tv", "what a lovely light", "set the thermostat to 70 and turn off the lights"):
            self.assertFalse(el.light_request(t), t)

    def test_scene_calls_script_and_notes_unavailable_light(self):
        old, el.LIGHT = el.LIGHT, "light.test"
        self.addCleanup(setattr, el, "LIGHT", old)
        ha = FakeHA(light="off")
        self.assertEqual(el.Lists(ha).scene("good night"), "Good night.")
        self.assertIn(("script", "turn_on", {"entity_id": "script.good_night"}), ha.calls)
        ha2 = FakeHA(light="unavailable")
        self.assertEqual(el.Lists(ha2).scene("movie mode"), "Movie mode. The light is not answering.")
        self.assertIn(("script", "turn_on", {"entity_id": "script.movie_mode"}), ha2.calls)


class TestTheRightItem(unittest.TestCase):
    def test_a_word_inside_another_word_is_not_that_item(self):
        ha = FakeHA(["rice", "eggplant", "almond milk"])
        L = el.Lists(ha)
        self.assertIsNone(L.handle(*el.match_list("remove ice")))
        self.assertEqual(L.handle(*el.match_list("remove egg from the shopping list")), "I did not find egg on the shopping list.")
        self.assertEqual(L.handle(*el.match_list("remove milk")), "Removed almond milk.")
        self.assertEqual(ha.items, ["rice", "eggplant"])


class TestHAClient(unittest.TestCase):
    def test_rest_shape_and_token_not_in_url(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers["Authorization"], body))
                out = json.dumps({"service_response": {el.ENTITY: {"items": [{"summary": "milk"}]}}}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = el.HAClient(f"http://127.0.0.1:{srv.server_port}", lambda: "SECRET")
            self.assertEqual(el.Lists(c).items(), ["milk"])
        finally:
            srv.shutdown()
        path, auth, body = seen[0]
        self.assertEqual(path, "/api/services/todo/get_items?return_response")
        self.assertEqual(auth, "Bearer SECRET")
        self.assertNotIn("SECRET", path)
        self.assertEqual(body, {"entity_id": "todo.shopping_list", "status": "needs_action"})

    def test_no_token_raises(self):
        with self.assertRaises(RuntimeError):
            el.HAClient("http://127.0.0.1:9", lambda: "").state("x")


class TestListenerHook(unittest.TestCase):
    """echo_listener.daily_hook on a Listener built without __init__: routes, kill switches, fall-through."""

    def mk(self):
        os.environ["ECHO_DUCK"] = "0"
        os.environ["ECHO_MEM"] = "0"
        import asyncio
        import tempfile
        import echo_listener as EL
        import echo_reminders as ER
        lst = EL.Listener.__new__(EL.Listener)
        lst.said = []

        class VS:
            state = "idle"

            def set(self, *a, **k):
                pass
        lst.vs, lst.lat = VS(), {}

        async def say(text, **k):
            lst.said.append(text)
        lst.say = say
        lst.ha_fake = FakeHA()
        lst.lists = el.Lists(lst.ha_fake)
        lst.timers = None
        lst.reminders = ER.ReminderManager(os.path.join(tempfile.mkdtemp(), "r.json"), clock=lambda: 1e9, speak=None)
        return EL, lst, asyncio

    def test_routes(self):
        EL, lst, asyncio = self.mk()
        run = lambda t: asyncio.run(lst.daily_hook(t))  # noqa: E731
        self.assertTrue(run("add milk to the shopping list"))
        self.assertEqual(lst.ha_fake.items, ["milk"])
        self.assertTrue(run("remind me in 5 minutes to stir"))
        self.assertEqual(len(lst.reminders.timers), 1)
        self.assertTrue(run("good night"))
        self.assertNotIn(("script", "turn_on", {"entity_id": "script.good_night"}), lst.ha_fake.calls)     # no light set up
        self.assertFalse(run("turn on the kitchen lights"))
        self.assertFalse(run("remove the garage door"))          # bare remove, not on the list: falls through to HA
        self.assertEqual(len(lst.said), 3)

    def test_kill_switches(self):
        EL, lst, asyncio = self.mk()
        for name in ("LISTS", "SCENES", "REMINDERS"):
            setattr(EL, name, False)
        try:
            for t in ("add milk to the shopping list", "good night", "remind me in 5 minutes to stir"):
                self.assertFalse(asyncio.run(lst.daily_hook(t)), t)
            self.assertEqual(lst.ha_fake.calls, [])
        finally:
            for name in ("LISTS", "SCENES", "REMINDERS"):
                setattr(EL, name, True)

    def test_ha_failure_speaks_sorry(self):
        EL, lst, asyncio = self.mk()

        def boom(*a, **k):
            raise OSError("down")
        lst.ha_fake.service = boom
        self.assertTrue(asyncio.run(lst.daily_hook("what's on my shopping list")))
        self.assertEqual(lst.said, ["Sorry, that did not work."])


if __name__ == "__main__":
    unittest.main()
