#!/usr/bin/env python3
"""Shopping list (S7) and voice scenes (S9) for the Echo Show 5, through Home Assistant's REST services.

Shopping: HA's `todo.shopping_list` entity, via the todo.add_item / get_items / remove_item services (direct
REST with the listener's token function: deterministic, no conversation-agent guessing).
    "add milk and eggs to the shopping list", "what's on my shopping list", "remove milk",
    "clear the shopping list"
Scenes: user-owned HA scripts in Home Assistant (homeassistant/packages/echo_assistant.yaml), run with script.turn_on:
    "good night" -> script.good_night, "movie mode" -> script.movie_mode, "bright lights" -> script.bright_lights
    ("activate good night", "cooking lights" work too). Echo brightness is NOT touched (echo-autodim owns it).

Short spoken replies: at most the first 6 items, then "and N more".
ECHO_LISTS=off / ECHO_SCENES=off turn them off in the listener (the phrases go to Home Assistant as before).
Tests: python3 test_echo_lists.py
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

import voice_commands

ENTITY = "todo.shopping_list"
LIGHT = os.environ.get("ECHO_LIGHT_ENTITY", "").strip()   # the light the scenes drive; empty = this house has none
NO_LIGHT = "No light is set up, so nothing changed."
_LIGHT_WORD = re.compile(r"\b(?:lights?|lamps?|light ?bulbs?|led(?:s| strip| lights?)?)\b")
_LIGHT_DO = re.compile(r"\b(?:turn|switch|put|shut|dim|brighten|kill|cut|flip|set|make|change)\b|^(?:the )?(?:[a-z]+ ){0,2}(?:lights?|lamps?) (?:on|off|out|up|down)\b|\b(?:on|off)$")
SAY_MAX = 6
LIST_INTENTS = frozenset({"list.add", "list.show", "list.remove", "list.clear"})
SCENE_INTENTS = frozenset({"scene.run"})

SCENES = {   # key -> (script entity, spoken reply)
    "good night": ("script.good_night", "Good night."),
    "movie mode": ("script.movie_mode", "Movie mode."),
    "bright lights": ("script.bright_lights", "Bright lights."),
}
_SCENE_RES = [
    (re.compile(r"(?:(?:activate|run|start|turn on|set|enable|do|use)(?: the)? )?(?:good ?night|goodnight)(?: scene| mode| routine)?"), "good night"),
    (re.compile(r"(?:(?:activate|run|start|turn on|set|enable|do|use)(?: the)? )?movie (?:mode|time|scene)"), "movie mode"),
    (re.compile(r"(?:(?:activate|run|start|turn on|set|enable|do|use)(?: the)? )?(?:bright lights|cooking lights|bright mode|cooking scene)"), "bright lights"),
]

LISTNAME = r"(?:(?:the|my|our) )?(?:(?:shopping|grocery|groceries|store) )?list"
SHOP = r"(?:(?:the|my|our) )?(?:shopping|grocery|groceries|store) list"
_ADD = [re.compile(r"(?:please )?(?:add|put|get|pick up) (?P<items>.+?) (?:to|on|onto|in) " + LISTNAME),
        re.compile(r"(?:please )?add to " + LISTNAME + r" (?P<items>.+)")]
_SHOW = [re.compile(r"what (?:is|are)(?: all)?(?: on| in) " + SHOP + r"(?: right now| today)?"),
         re.compile(r"(?:read|show|tell|check|list|give)(?: me)? " + SHOP),
         re.compile(r"what do i (?:need|have) (?:to buy|to get|on " + SHOP + r")"),
         re.compile(r"(?:do i have|is there) anything on " + SHOP)]
_REMOVE = [re.compile(r"(?:remove|delete|take|cross|strike|check) (?P<items>.+?) (?:off|from|out of|off of) " + LISTNAME),
           re.compile(r"(?:remove|delete|cross off|strike|check off) " + LISTNAME + r" (?P<items>.+)"),
           re.compile(r"(?:remove|delete|cross off|check off) (?P<items>.+)")]    # bare: only if the list has it
_CLEAR = [re.compile(r"(?:clear|empty|wipe|delete|reset|erase|remove everything (?:from|off)) " + LISTNAME),
          re.compile(r"(?:clear|empty|wipe|delete) (?:everything|all|all items|all of it) (?:from|off|on|in) " + LISTNAME)]


def split_items(s: str) -> list[str]:
    s = re.sub(r"^(?:some|a|an|the) ", "", s.strip())
    parts = re.split(r"\s*(?:,| and | & |\bplus\b)\s*", s)
    out = []
    for p in parts:
        p = re.sub(r"^(?:and |some |a |an |the )+", "", p.strip())
        if p and p not in out:
            out.append(p)
    return out[:12]


def match_list(text: str):
    t = voice_commands.normalize((text or "").replace(",", " and "))   # "milk, eggs and bread": the commas are separators
    if not t:
        return None, {}
    for r in _CLEAR:
        if r.fullmatch(t):
            return "list.clear", {}
    for r in _SHOW:
        if r.fullmatch(t):
            return "list.show", {}
    for r in _ADD:
        m = r.fullmatch(t)
        if m and "timer" not in m.group("items").split():
            items = split_items(m.group("items"))
            if items:
                return "list.add", {"items": items}
    for i, r in enumerate(_REMOVE):
        m = r.fullmatch(t)
        if m:
            items = split_items(m.group("items"))
            if items and not (i == 2 and re.search(r"\b(?:timers?|reminders?|alarms?|music|spotify|song|video|everything|all)\b", t)):
                return "list.remove", {"items": items, "bare": i == 2}
    return None, {}


def match_scene(text: str):
    t = voice_commands.normalize(text)
    for r, key in _SCENE_RES:
        if r.fullmatch(t):
            return "scene.run", {"scene": key}
    return None, {}


def light_request(text: str) -> bool:
    """"turn off the kitchen light", "lights out": a command for a light. Not "light rain", "traffic light" or the screen."""
    t = voice_commands.normalize(text)
    return bool(_LIGHT_WORD.search(t) and _LIGHT_DO.search(t)) and not re.search(r"\b(?:light rain|light snow|traffic lights?|flashlight|screen|timer|song|play|thermostat|temperature|degrees)\b", t)


def say_items(items: list[str]) -> str:
    head = items[:SAY_MAX]
    if len(head) == 1:
        s = head[0]
    else:
        s = ", ".join(head[:-1]) + (", and " if len(head) > 2 else " and ") + head[-1]
    if len(items) > SAY_MAX:
        s = ", ".join(head) + f", and {len(items) - SAY_MAX} more"
    return s


class HAClient:
    """Minimal HA REST client; the token comes from the listener's ha_token() and is never logged."""

    def __init__(self, url, token_fn, timeout=8):
        self.url, self.token_fn, self.timeout = url.rstrip("/"), token_fn, timeout

    def _req(self, path, payload=None):
        tok = self.token_fn()
        if not tok:
            raise RuntimeError("no HA_TOKEN")
        req = urllib.request.Request(self.url + path, data=None if payload is None else json.dumps(payload).encode(),
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=self.timeout).read() or b"null")

    def service(self, domain, service, data, response=False):
        return self._req(f"/api/services/{domain}/{service}" + ("?return_response" if response else ""), data)

    def state(self, entity):
        return self._req(f"/api/states/{entity}")


class Lists:
    """ha: object with .service(domain, service, data, response=False) and .state(entity); sync (run via to_thread)."""

    def __init__(self, ha, log=None):
        self.ha, self.log = ha, log or (lambda m: None)

    def items(self, status="needs_action") -> list[str]:
        r = self.ha.service("todo", "get_items", {"entity_id": ENTITY, "status": status}, response=True)
        rows = ((r or {}).get("service_response") or {}).get(ENTITY, {}).get("items", [])
        return [x["summary"] for x in rows if isinstance(x, dict) and x.get("summary")]

    def _find(self, have: list[str], want: str):
        w = want.lower().strip()
        for h in have:
            if h.lower() == w:
                return h
        for h in have:
            if w in h.lower() or h.lower() in w:
                return h
        singular = w[:-1] if w.endswith("s") else w + "s"
        return next((h for h in have if h.lower() == singular), None)

    def handle(self, intent, args):
        """-> reply sentence, or None = not mine (a bare 'remove X' where X is not on the list)."""
        if intent == "list.add":
            have = [h.lower() for h in self.items()]
            added = []
            for it in args["items"]:
                if it.lower() in have:
                    continue
                self.ha.service("todo", "add_item", {"entity_id": ENTITY, "item": it})
                added.append(it)
            if not added:
                return f"{say_items(args['items'])} already on the shopping list."
            return f"Added {say_items(added)} to the shopping list."
        if intent == "list.show":
            have = self.items()
            if not have:
                return "Your shopping list is empty."
            n = len(have)
            return f"Your shopping list has {n} item{'s' if n != 1 else ''}: {say_items(have)}."
        if intent == "list.remove":
            have = self.items()
            hits = [self._find(have, it) for it in args["items"]]
            gone = [h for h in dict.fromkeys(hits) if h]
            if not gone:
                if args.get("bare"):
                    return None
                return f"I did not find {say_items(args['items'])} on the shopping list."
            self.ha.service("todo", "remove_item", {"entity_id": ENTITY, "item": gone})
            return f"Removed {say_items(gone)}."
        if intent == "list.clear":
            have = self.items()
            done = self.items("completed")
            if not have and not done:
                return "The shopping list is already empty."
            if have + done:
                self.ha.service("todo", "remove_item", {"entity_id": ENTITY, "item": have + done})
            return f"Shopping list cleared. {len(have)} item{'s' if len(have) != 1 else ''} removed."
        return ""

    def scene(self, key):
        script, reply = SCENES[key]
        if not LIGHT:                    # all three scenes only drive a light: never sound as if something happened
            return f"{reply} {NO_LIGHT}"
        try:
            st = (self.ha.state(LIGHT) or {}).get("state")
        except Exception:
            st = None
        self.ha.service("script", "turn_on", {"entity_id": script})
        if st == "unavailable":
            reply += " The light is not answering."
        return reply
