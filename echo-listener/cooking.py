#!/usr/bin/env python3
"""Cooking mode for the Echo Show 5.

Pure stdlib, no imports from the listener. Everything that touches the outside is injected, so the
tests run with no bridge, no Echo and no clock:

    ck = Cooking(timers=TimerManager, say=async fn(text), open_page=async fn(), close_page=async fn(),
                 post=fn(path, payload, timeout) -> dict (blocking; the bridge's local port),
                 busy=fn() -> bool, clock=time.time, store=Store(dir), log=fn(msg))
    hit = ck.match(text, vi=None, claude_q=None, ctx=None)   # -> (intent, args) or None; only cooking phrases
    reply = await ck.handle(intent, args, text)               # -> sentence spoken by the caller ("" = silent)
    reply = await ck.button(cmd)                              # touch bar: next back repeat ingredients ack
    ck.unknown_short(text)                                    # -> "I heard ..." for a 1-3 word phrase nobody owns
    ck.page_state()                                           # dict for the bridge's /api/kitchen (the page)
    ck.active()                                               # a recipe is open (or being fetched)

States: idle, fetching, overview, step, ingredients, done. The recipe comes from the bridge's
POST /api/recipe (claude -p with a JSON schema; 127.0.0.1:5101 only) or from a saved favorite/cache under
~/.local/share/echo-kitchen/ (favorites load with no network). Amounts are scaled here; the bridge is
asked again only when a step's text itself holds an amount. Unit conversions are local (convert(),
conversion_answer()); substitutions and other cooking questions go to the same bridge endpoint with the
recipe as context. ECHO_COOKING=off turns cooking mode off in the listener.
Run the tests: python3 -I test_cooking.py
"""
from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import time
import urllib.request

KITCHEN_DIR = os.path.expanduser(os.environ.get("ECHO_KITCHEN_DIR", "~/.local/share/echo-kitchen"))
DEFAULT_SERVINGS = int(os.environ.get("ECHO_COOKING_SERVINGS", "2") or 2)
RECIPE_URL = os.environ.get("ECHO_RECIPE_URL", "http://127.0.0.1:5101")   # the bridge's local-only port
FETCH_TIMEOUT = 50.0      # s; the bridge gives up at 45 s (both attempts)
ASK_TIMEOUT = 30.0
MOMENT_AFTER = 2.5        # s; a question still waiting this long gets a spoken "One moment."
IDLE_END_S = 3 * 3600     # cooking ends by itself after 3 h with no command and no running timer
CACHE_DAYS = 30
CONFIRM_S = 30.0          # "Stop cooking? Two timers are still running" waits this long for yes / no

IDLE, FETCHING, OVERVIEW, STEP, INGREDIENTS, DONE = "idle", "fetching", "overview", "step", "ingredients", "done"
BUTTONS = frozenset({"next", "back", "repeat", "ingredients", "ack", "start"})

# ------------------------------------------------------------------ validation
LIMITS = {"steps": (1, 30), "ingredients": (1, 40), "step_chars": (5, 260), "timer": (10, 6 * 3600),
          "servings": (1, 24), "title_chars": (1, 80)}
UNIT_WORDS = (r"cups?|c\.|tablespoons?|tbsps?|tbs|tsps?|teaspoons?|ounces?|oz|pounds?|lbs?|grams?|g|kg|"
              r"kilograms?|ml|milliliters?|millilitres?|liters?|litres?|l|quarts?|pints?|gallons?|cloves?|"
              r"pinch(?:es)?|dash(?:es)?|cans?|sticks?|slices?|inch(?:es)?")
NUM = r"(?:\d+(?:[./]\d+)?|\d+\s+\d/\d|one|two|three|four|five|six|seven|eight|nine|ten|twelve|half|a quarter|a third)"
AMOUNT_RE = re.compile(r"\b" + NUM + r"[\s-]+(?:" + UNIT_WORDS + r")\b", re.I)
# "8 inch skillet", "2 inch pieces": a size, not an amount to scale
SIZE_RE = re.compile(r"\b\d+[\s-]+inch(?:es)?\b(?=\s+(?:skillet|pan|pieces?|cubes?|chunks?|dish|pot|deep|thick|long))", re.I)


def validate(r):
    """-> (clean recipe dict, "") or (None, why). The same rules as the bridge (it retries once)."""
    if not isinstance(r, dict):
        return None, "not an object"
    title = str(r.get("title") or "").strip()
    if not LIMITS["title_chars"][0] <= len(title) <= LIMITS["title_chars"][1]:
        return None, "title"
    try:
        servings = int(r.get("servings"))
    except (TypeError, ValueError):
        return None, "servings"
    if not LIMITS["servings"][0] <= servings <= LIMITS["servings"][1]:
        return None, "servings range"
    try:
        total = max(0, min(int(r.get("total_minutes") or 0), 24 * 60))
    except (TypeError, ValueError):
        total = 0
    ings, steps = r.get("ingredients"), r.get("steps")
    if not isinstance(ings, list) or not LIMITS["ingredients"][0] <= len(ings) <= LIMITS["ingredients"][1]:
        return None, "ingredient count"
    if not isinstance(steps, list) or not LIMITS["steps"][0] <= len(steps) <= LIMITS["steps"][1]:
        return None, "step count"
    out_i = []
    for i in ings:
        if not isinstance(i, dict) or not str(i.get("item") or "").strip():
            return None, "ingredient item"
        q = i.get("qty")
        if q is not None:
            try:
                q = float(q)
            except (TypeError, ValueError):
                return None, "ingredient qty"
            if not 0 < q < 10000:
                q = None
        d = {"qty": q, "unit": str(i.get("unit") or "").strip()[:20], "item": str(i["item"]).strip()[:60]}
        if str(i.get("note") or "").strip():
            d["note"] = str(i["note"]).strip()[:60]
        out_i.append(d)
    out_s = []
    for s in steps:
        if not isinstance(s, dict):
            return None, "step"
        text = " ".join(str(s.get("text") or "").split())
        if not LIMITS["step_chars"][0] <= len(text) <= LIMITS["step_chars"][1]:
            return None, "step length"
        d = {"text": text}
        ts = s.get("timer_seconds")
        if ts not in (None, 0, ""):
            try:
                ts = int(ts)
            except (TypeError, ValueError):
                return None, "timer"
            if not LIMITS["timer"][0] <= ts <= LIMITS["timer"][1]:
                return None, "timer range"
            d["timer_seconds"] = ts
            name = " ".join(str(s.get("timer_name") or "").split()[:3])[:24]
            d["timer_name"] = name or "step"
        out_s.append(d)
    return {"title": title, "servings": servings, "total_minutes": total, "ingredients": out_i, "steps": out_s}, ""


def has_amounts(recipe) -> bool:
    """True if any step's text holds an amount ("1 tablespoon soy sauce"): local scaling would leave it wrong."""
    for s in recipe.get("steps", []):
        t = SIZE_RE.sub("", s.get("text", ""))
        if AMOUNT_RE.search(t):
            return True
    return False


# ------------------------------------------------------------------ quantities
FRACS = ((0.0, ""), (0.25, "1/4"), (1 / 3, "1/3"), (0.5, "1/2"), (2 / 3, "2/3"), (0.75, "3/4"), (1.0, ""))
FRAC_WORDS = {"1/4": "a quarter", "1/3": "a third", "1/2": "a half", "2/3": "two thirds", "3/4": "three quarters"}
ROUND_UP_ITEMS = re.compile(r"\b(?:eggs?|cloves?|yolks?|whites?|lemons?|limes?|onions?|cans?)\b", re.I)


def round_qty(q, whole=False):
    """Round to a friendly fraction (1/4 1/3 1/2 2/3 3/4) -> (whole part, fraction string). whole=True: round up."""
    if q is None:
        return None
    if whole:
        import math
        return (max(1, math.ceil(q - 1e-9)), "")
    if q >= 10:
        return (int(round(q)), "")
    w = int(q)
    frac = q - w
    best = min(FRACS, key=lambda f: abs(f[0] - frac))
    if best[0] == 1.0:
        return (w + 1, "")
    if w == 0 and best[0] == 0.0:
        return (0, "1/4") if q > 0 else (0, "")   # never "0 cups" for a real amount
    return (w, best[1])


def qty_text(q, whole=False, spoken=False) -> str:
    r = round_qty(q, whole)
    if r is None:
        return ""
    w, f = r
    if spoken:
        if not f:
            return str(w)
        fw = FRAC_WORDS[f]
        return f"{w} and {fw}" if w else fw
    if not f:
        return str(w)
    return f"{w} {f}" if w else f


def scale_ingredient(ing, factor):
    d = dict(ing)
    if d.get("qty") is not None:
        d["qty"] = d["qty"] * factor
    return d


def _whole(ing) -> bool:
    """Eggs, cloves, lemons...: counted things are rounded up to a whole one when scaled."""
    unit = ing.get("unit", "").lower()
    if re.search(r"\bcloves?\b", unit):
        return True
    return bool(ROUND_UP_ITEMS.search(ing.get("item", ""))) and unit in ("", "large", "medium", "small", "whole")


def amount_text(ing) -> str:
    """'1 1/2 cups' for the page (scaled already)."""
    return " ".join(p for p in (qty_text(ing.get("qty"), whole=_whole(ing)), ing.get("unit", "")) if p)


def ing_line(ing, spoken=False) -> str:
    q = qty_text(ing.get("qty"), whole=_whole(ing), spoken=spoken)
    parts = [p for p in (q, ing.get("unit", ""), ing.get("item", "")) if p]
    line = " ".join(parts)
    if ing.get("note") and not spoken:
        line += f", {ing['note']}"
    return line


# ------------------------------------------------------------------ unit conversions (local, deterministic)
VOLUME_ML = {"teaspoon": 4.92892, "tablespoon": 14.7868, "cup": 236.588, "fluid ounce": 29.5735,
             "milliliter": 1.0, "liter": 1000.0, "pint": 473.176, "quart": 946.353, "gallon": 3785.41}
WEIGHT_G = {"gram": 1.0, "kilogram": 1000.0, "ounce": 28.3495, "pound": 453.592}
UNIT_ALIASES = {
    "tsp": "teaspoon", "tsps": "teaspoon", "teaspoons": "teaspoon", "teaspoon": "teaspoon",
    "tbsp": "tablespoon", "tbsps": "tablespoon", "tbs": "tablespoon", "tablespoons": "tablespoon",
    "tablespoon": "tablespoon", "cups": "cup", "cup": "cup", "c": "cup",
    "fl oz": "fluid ounce", "fluid ounces": "fluid ounce", "fluid ounce": "fluid ounce",
    "ml": "milliliter", "milliliters": "milliliter", "milliliter": "milliliter", "millilitres": "milliliter",
    "millilitre": "milliliter", "mls": "milliliter",
    "l": "liter", "liters": "liter", "liter": "liter", "litres": "liter", "litre": "liter",
    "pints": "pint", "pint": "pint", "quarts": "quart", "quart": "quart", "gallons": "gallon", "gallon": "gallon",
    "g": "gram", "grams": "gram", "gram": "gram", "grammes": "gram", "kg": "kilogram", "kilograms": "kilogram",
    "kilogram": "kilogram", "kilos": "kilogram", "kilo": "kilogram",
    "oz": "ounce", "ounces": "ounce", "ounce": "ounce", "lb": "pound", "lbs": "pound", "pounds": "pound",
    "pound": "pound",
}
# grams per US cup (USDA / King Arthur style averages); weight <-> volume only for these
DENSITY_G_PER_CUP = {
    "all purpose flour": 120, "flour": 120, "bread flour": 127, "whole wheat flour": 113, "sugar": 200,
    "granulated sugar": 200, "white sugar": 200, "brown sugar": 213, "powdered sugar": 120, "icing sugar": 120,
    "butter": 227, "water": 237, "milk": 242, "buttermilk": 242, "heavy cream": 238, "cream": 238,
    "vegetable oil": 218, "olive oil": 216, "oil": 218, "honey": 340, "maple syrup": 315,
    "rolled oats": 90, "oats": 90, "rice": 185, "white rice": 185, "cocoa powder": 85, "cocoa": 85,
    "cornstarch": 128, "corn starch": 128, "salt": 292, "table salt": 292, "kosher salt": 135,
    "baking soda": 220, "baking powder": 192, "yogurt": 245, "sour cream": 230, "peanut butter": 258,
    "chocolate chips": 170, "grated parmesan": 100, "parmesan": 100, "shredded cheese": 113, "cheese": 113,
    "breadcrumbs": 108, "panko": 50, "soy sauce": 255,
}
NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
             "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "hundred": 100, "dozen": 12}
FRAC_NUM = {"half": 0.5, "a half": 0.5, "quarter": 0.25, "a quarter": 0.25, "third": 1 / 3, "a third": 1 / 3,
            "two thirds": 2 / 3, "three quarters": 0.75, "three fourths": 0.75}


def parse_number(s):
    """'2' '1.5' '1/2' '1 1/2' 'one and a half' 'a' 'half a' 'two hundred' -> float, or None."""
    s = " ".join(s.lower().replace("-", " ").split())
    s = re.sub(r"^half an?$", "half", s)
    if not s:
        return None
    m = re.fullmatch(r"(\d+)\s+(\d+)/(\d+)", s)
    if m:
        return int(m.group(1)) + int(m.group(2)) / int(m.group(3))
    m = re.fullmatch(r"(\d+)/(\d+)", s)
    if m and int(m.group(2)):
        return int(m.group(1)) / int(m.group(2))
    try:
        return float(s)
    except ValueError:
        pass
    m = re.fullmatch(r"(.+?) and (?:a )?(half|quarter|third|a half|a quarter|a third|three quarters)", s)
    if m:
        a = parse_number(m.group(1))
        return None if a is None else a + FRAC_NUM[m.group(2)]
    if s in FRAC_NUM:
        return FRAC_NUM[s]
    total, cur = 0, 0
    for w in s.split():
        if w in ("hundred",):
            cur = max(cur, 1) * 100
        elif w in NUM_WORDS:
            cur += NUM_WORDS[w]
        elif w == "and":
            continue
        else:
            return None
    total += cur
    return float(total) if total else None


def norm_unit(u):
    u = " ".join(u.lower().replace(".", "").split())
    return UNIT_ALIASES.get(u) or UNIT_ALIASES.get(u.rstrip("s"))


def _density(item):
    if not item:
        return None
    it = " ".join(re.sub(r"[^a-z ]", " ", item.lower()).split())
    it = re.sub(r"^(?:of |the )+", "", it)
    if it in DENSITY_G_PER_CUP:
        return DENSITY_G_PER_CUP[it]
    for k in sorted(DENSITY_G_PER_CUP, key=len, reverse=True):     # "unsalted butter" -> butter
        if re.search(r"\b" + re.escape(k) + r"\b", it):
            return DENSITY_G_PER_CUP[k]
    return None


def convert(qty, frm, to, item=None):
    """qty in unit `frm` -> unit `to` (canonical names, see UNIT_ALIASES), or None if it cannot be done
    without guessing (weight <-> volume needs a known ingredient)."""
    if frm == to:
        return qty
    if frm in VOLUME_ML and to in VOLUME_ML:
        return qty * VOLUME_ML[frm] / VOLUME_ML[to]
    if frm in WEIGHT_G and to in WEIGHT_G:
        return qty * WEIGHT_G[frm] / WEIGHT_G[to]
    d = _density(item)
    if d is None:
        return None
    if frm in VOLUME_ML and to in WEIGHT_G:
        return qty * VOLUME_ML[frm] / VOLUME_ML["cup"] * d / WEIGHT_G[to]
    if frm in WEIGHT_G and to in VOLUME_ML:
        return qty * WEIGHT_G[frm] / d * VOLUME_ML["cup"] / VOLUME_ML[to]
    return None


def f_to_c(f):
    return (f - 32) * 5 / 9


def c_to_f(c):
    return c * 9 / 5 + 32


def say_num(x, unit):
    """A spoken amount: 1/4..3/4 fractions under 10, whole numbers above, grams to the nearest 5."""
    plural = unit + ("s" if not unit.endswith("s") else "")
    if unit in ("gram", "milliliter"):
        n = int(round(x / 5.0) * 5) if x >= 20 else int(round(x))
        n = max(n, 1)
        return f"{n} {unit if n == 1 else plural}"
    if x < 0.2:
        return f"{x:.2g} {plural}"
    if x >= 10:
        n = int(round(x))
        return f"{n} {plural}"
    t = qty_text(x, spoken=True)
    if t == "0":
        t = f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{t} {unit if t in ('1', 'a quarter', 'a third', 'a half', 'two thirds', 'three quarters') else plural}"


UNIT_PAT = r"(fl oz|fluid ounces?|tbsps?|tbs|tsps?|teaspoons?|tablespoons?|cups?|ml|mls|milliliters?|millilitres?|" \
           r"liters?|litres?|l|pints?|quarts?|gallons?|grams?|g|kg|kilos?|kilograms?|oz|ounces?|lbs?|pounds?)"
TEMP_PAT = r"(f|c|fahrenheit|celsius|centigrade)"


def conversion_answer(text, recipe=None, factor=1.0):
    """A unit conversion question -> the spoken answer, or None if `text` is not one (or cannot be done
    without guessing: then the caller may ask Claude). Temperatures, volume, weight, and cups <-> grams for
    common ingredients. With a recipe: 'how much soy sauce in grams' converts that ingredient's scaled amount."""
    t = re.sub(r"\.(?!\d)", " ", text.lower().replace("°", " degrees "))     # keep decimal points only
    t = " ".join(re.sub(r"[^a-z0-9/. ]", " ", t).split())
    t = re.sub(r"^(?:hey )?(?:jarvis|claude) ", "", t)
    # temperatures
    m = re.fullmatch(r"(?:what is |what s |whats |convert |how much is |how hot is )?(\d+(?:\.\d+)?) (?:degrees )?"
                     + TEMP_PAT + r" (?:in|to|into) (?:degrees )?" + TEMP_PAT, t)
    if m:
        v, a, b = float(m.group(1)), m.group(2)[0], m.group(3)[0]
        if a == b:
            return None
        if a == "f":
            return f"{int(v)} degrees Fahrenheit is about {int(round(f_to_c(v)))} degrees Celsius."
        return f"{int(v)} degrees Celsius is about {int(round(c_to_f(v)))} degrees Fahrenheit."
    m = re.fullmatch(r"(?:what is |what s |whats |convert |how much is )?(\d+(?:\.\d+)?) degrees (?:in|to|into) "
                     + TEMP_PAT, t)
    if m:   # "350 degrees in celsius": an oven temperature, so the other scale
        v = float(m.group(1))
        if m.group(2)[0] == "c":
            return f"{int(v)} degrees Fahrenheit is about {int(round(f_to_c(v)))} degrees Celsius."
        return f"{int(v)} degrees Celsius is about {int(round(c_to_f(v)))} degrees Fahrenheit."
    # "how many tablespoons (are) in a cup (of flour)"
    m = re.fullmatch(r"how many " + UNIT_PAT + r" (?:are |is )?(?:there )?in (.+?) " + UNIT_PAT
                     + r"(?: of (.+?))?", t)
    if m:
        to, qs, frm, item = m.group(1), m.group(2), m.group(3), m.group(4)
        return _conv_reply(qs, frm, to, item)
    # "how many grams is 2 cups of flour"
    m = re.fullmatch(r"how many " + UNIT_PAT + r" (?:is|are|in|make) (.+?) " + UNIT_PAT + r"(?: of (.+?))?", t)
    if m:
        return _conv_reply(m.group(2), m.group(3), m.group(1), m.group(4))
    # "(what is|convert) 200 grams (of flour) (in|to) cups"
    m = re.fullmatch(r"(?:what is |what s |whats |convert |how much is )?(.+?) " + UNIT_PAT
                     + r"(?: of (.+?))? (?:in|to|into) " + UNIT_PAT, t)
    if m:
        return _conv_reply(m.group(1), m.group(2), m.group(4), m.group(3))
    # recipe ingredient: "how much soy sauce in grams" / "how much flour is that in cups"
    if recipe:
        m = re.fullmatch(r"how much (.+?) (?:is that |is it |do i need )?(?:in|to) " + UNIT_PAT, t)
        if m:
            ing = find_ingredient(recipe, m.group(1))
            if ing and ing.get("qty") is not None:
                frm = norm_unit(ing.get("unit", ""))
                to = norm_unit(m.group(2))
                if frm and to:
                    v = convert(ing["qty"] * factor, frm, to, ing.get("item"))
                    if v is not None:
                        return f"{ing_line(scale_ingredient(ing, factor), spoken=True)} is about {say_num(v, to)}."
    return None


def _conv_reply(qs, frm_raw, to_raw, item=None):
    q = parse_number(qs)
    frm, to = norm_unit(frm_raw), norm_unit(to_raw)
    if q is None or not frm or not to or frm == to:
        return None
    v = convert(q, frm, to, item)
    if v is None:
        return None
    what = f" of {item}" if item else ""
    return f"{say_num(q, frm)}{what} is about {say_num(v, to)}."


def find_ingredient(recipe, name):
    name = re.sub(r"^(?:the|of|some) ", "", name.lower().strip())
    items = [i.get("item", "").lower() for i in recipe.get("ingredients", [])]
    for i, it in enumerate(items):
        if name == it:
            return recipe["ingredients"][i]
    for i, it in enumerate(items):
        if name in it or (len(it) > 3 and it in name):
            return recipe["ingredients"][i]
    close = difflib.get_close_matches(name, items, n=1, cutoff=0.7)
    return recipe["ingredients"][items.index(close[0])] if close else None


# ------------------------------------------------------------------ storage
def slug(s) -> str:
    return "-".join(re.sub(r"[^a-z0-9 ]", " ", str(s).lower()).split())[:60] or "recipe"


class Store:
    """cache/<slug>-<servings>.json (30 days) and favorites/<slug>.json (until removed), plus state.json."""

    def __init__(self, root=None, clock=time.time):
        self.root = root or KITCHEN_DIR
        self.clock = clock

    def _p(self, *a):
        return os.path.join(self.root, *a)

    def _write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)

    def _read(self, path):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def cache_put(self, dish, servings, recipe):
        self._write(self._p("cache", f"{slug(dish)}-{int(servings)}.json"), {"saved": self.clock(), "recipe": recipe})
        self.prune()

    def cache_get(self, dish, servings):
        d = self._read(self._p("cache", f"{slug(dish)}-{int(servings)}.json"))
        if not d or self.clock() - float(d.get("saved", 0)) > CACHE_DAYS * 86400:
            return None
        r, _ = validate(d.get("recipe"))
        return r

    def prune(self):
        cdir = self._p("cache")
        try:
            names = os.listdir(cdir)
        except OSError:
            return
        for n in names:
            p = os.path.join(cdir, n)
            d = self._read(p)
            try:
                saved = float(d.get("saved", 0)) if isinstance(d, dict) else 0.0
            except (TypeError, ValueError):
                saved = 0.0
            if self.clock() - saved > CACHE_DAYS * 86400:
                try:
                    os.remove(p)
                except OSError:
                    pass

    def favorites(self):
        fdir = self._p("favorites")
        out = {}
        try:
            names = sorted(os.listdir(fdir))
        except OSError:
            return out
        for n in names:
            if n.endswith(".json"):
                d = self._read(os.path.join(fdir, n))
                r, _ = validate(d.get("recipe") if isinstance(d, dict) and "recipe" in d else d)
                if r:
                    out[n[:-5]] = r
        return out

    def favorite_find(self, dish, cutoff=0.75):
        favs = self.favorites()
        if not favs:
            return None
        s = slug(dish)
        if s in favs:
            return favs[s]
        by_title = {slug(r["title"]): r for r in favs.values()}
        if s in by_title:
            return by_title[s]
        keys = list(favs) + list(by_title)
        close = difflib.get_close_matches(s, keys, n=1, cutoff=cutoff)
        if close:
            return favs.get(close[0]) or by_title.get(close[0])
        return None

    def favorite_save(self, recipe):
        self._write(self._p("favorites", f"{slug(recipe['title'])}.json"), {"saved": self.clock(), "recipe": recipe})

    def favorite_remove(self, name):
        favs = self.favorites()
        s = slug(name)
        keys = list(favs)
        hit = s if s in favs else next((k for k in keys if slug(favs[k]["title"]) == s), None)
        if hit is None:
            close = difflib.get_close_matches(s, keys, n=1, cutoff=0.75)
            hit = close[0] if close else None
        if hit is None:
            return None
        try:
            os.remove(self._p("favorites", hit + ".json"))
        except OSError:
            return None
        return favs[hit]["title"]

    def state_save(self, d):
        try:
            self._write(self._p("state.json"), d)
        except OSError:
            pass

    def state_load(self):
        return self._read(self._p("state.json"))


def http_post(path, payload, timeout):
    req = urllib.request.Request(RECIPE_URL + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        body = urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as e:     # the bridge answers errors as JSON too
        body = e.read()
    return json.loads(body)


# ------------------------------------------------------------------ phrases
WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
            "ten": 10, "eleven": 11, "twelve": 12, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
            "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "a couple": 2, "a dozen": 12,
            "to": 2, "too": 2, "for": 4, "ate": 8}


def word_int(w):
    w = w.strip()
    if w.isdigit():
        return int(w)
    return WORD_NUM.get(w)


START_RE = re.compile(r"^(?:start cooking|let s cook|lets cook|let us cook|cook|i want to cook|we re cooking|"
                      r"(?:get|find|give) me a recipe for|(?:a )?recipe for|show me a recipe for)\s+(?:some |a |an |the )?(.+?)"
                      r"(?:\s+for\s+(\w+)(?:\s+(?:people|servings|persons|of us))?)?$")
STOP_RE = re.compile(r"^(?:(?:stop|end|quit|exit|cancel|finish|close)(?:ed)? (?:the )?(?:cooking|recipe)(?: mode)?|"
                     r"i m (?:all )?done cooking|we re (?:all )?done cooking|done cooking|no more cooking|"
                     r"i m done|we re done|i m all done|that s all)$")
NEXT_WORDS = {"next", "next step", "next one", "what s next", "whats next", "go on", "keep going", "go ahead",
              "done", "ok next", "okay next", "finished", "i m done with that", "next please", "and then",
              "then what", "what now", "what do i do next", "move on"}
BACK_WORDS = {"back", "go back", "previous", "previous step", "step back", "back one", "go back one",
              "one step back", "last one", "the step before"}
REPEAT_WORDS = {"repeat", "repeat that", "repeat the step", "say that again", "again", "what was that",
                "come again", "read it again", "read the step", "read the step again", "what s the step",
                "what was the step", "current step", "say it again", "pardon", "what", "sorry", "huh",
                "repeat it", "one more time"}
ING_WORDS = {"ingredients", "the ingredients", "show the ingredients", "show me the ingredients", "what do i need",
             "list the ingredients", "read the ingredients", "what are the ingredients", "ingredient list",
             "ingredients please", "what goes in it", "what s in it"}
TO_STEP_WORDS = {"the step", "back to the step", "show the step", "show me the step"}
SHOW_WORDS = {"show the recipe", "show me the recipe", "back to the recipe", "open the recipe", "show cooking",
              "cooking page", "show the cooking page", "recipe"}
START_WORDS = {"start", "let s start", "lets start", "begin", "let s begin", "let s go", "go", "first step",
               "start the recipe", "start from the beginning", "from the top"}
TIMER_START_RE = re.compile(r"^(?:start|set|begin) (?:the |that |a )?(?:step |suggested |recipe )?timer(?: please)?$")
SAVE_RE = re.compile(r"^(?:save|keep|remember|favorite|bookmark) (?:this|the|that) recipe(?: please)?$")
FORGET_RE = re.compile(r"^(?:forget|delete|remove) (?:the |my )?(.+?) recipe$")
SCALE_RE = re.compile(r"^(?:make (?:it|this|that|the recipe)|scale (?:it|this|the recipe)(?: to)?|change (?:it )?to|"
                      r"(?:make|scale) (?:it )?enough|i need it|cook|let s make it)\s+(?:for\s+)?(\w+)"
                      r"(?:\s+(?:people|servings|persons|portions))?$|^for (\w+) (?:people|servings|persons|portions)$")
DOUBLE_RE = re.compile(r"^(?:double|twice|2x)(?: it| the recipe| this)?$")
HALF_RE = re.compile(r"^(?:half|halve|cut)(?: it| the recipe| this)?(?: in half)?$")
GOTO_RE = re.compile(r"^(?:go to |skip to |jump to |read |back to )?(?:step|stop|stuff) (\w+)$|"
                     r"^(?:go to |skip to |jump to |read )?the (first|last) step$|^(first|last) step$")
HOW_MUCH_RE = re.compile(r"^how (?:much|many) (?!time\b|longer\b|left\b|is left\b)(.+?)"
                         r"(?: do i need| does it need| do i use| goes in| is it| go in| in it| in the recipe)?$")
SUB_RE = re.compile(r"\b(?:instead of|substitute|substitution|swap|replace|replacement for|in place of|"
                    r"i (?:don t|do not) have|i m out of|i ran out of|out of|without)\b")
MUSIC_RE = re.compile(r"\b(?:song|songs|track|tracks|music|spotify|album|playlist|podcast|episode|volume|skip)\b")
VIDEO_RE = re.compile(r"^(?:show|open|play)(?: me)? (?:the )?(?:spotify )?video$")
YES_RE = re.compile(r"^(?:yes|yeah|yep|yup|sure|ok|okay|yes stop|yes please|do it|stop it|stop cooking)$")
NO_RE = re.compile(r"^(?:no|nope|keep cooking|don t|do not|cancel|never mind|no thanks|wait)$")
FUZZY_VOCAB = {"next": "next", "next step": "next", "back": "back", "go back": "back", "previous": "back",
               "repeat": "repeat", "say that again": "repeat", "ingredients": "ingredients",
               # common STT slips for the short words, heard at a noisy stove
               "neck": "next", "nest": "next", "text": "next", "nex": "next", "necks": "next", "next up": "next",
               "bag": "back", "pack": "back", "bach": "back", "bat": "back", "beck": "back",
               "repeal": "repeat", "re peat": "repeat", "ingredient": "ingredients", "in gredients": "ingredients"}


def norm(text) -> str:
    t = text.lower().strip()
    t = re.sub(r"^(?:hey |ok |okay )?jarvis\b[,.!?]*\s*", "", t)
    t = t.replace("'", " ").replace("’", " ")
    t = re.sub(r"[^a-z0-9/ ]", " ", t)
    t = " ".join(t.split())
    t = re.sub(r"^(?:please |um |uh |so |and |okay |ok )+", "", t)
    t = re.sub(r" please$", "", t)
    return t


# ------------------------------------------------------------------ the state machine
class Cooking:
    def __init__(self, timers=None, say=None, open_page=None, close_page=None, post=None, busy=None,
                 clock=time.time, store=None, log=None, servings=None):
        self.timers = timers
        self.say = say
        self.open_page = open_page
        self.close_page = close_page
        self.post = post or http_post
        self.busy = busy or (lambda: False)
        self.clock = clock
        self.store = store or Store(clock=clock)
        self.log = log or (lambda m: None)
        self.default_servings = servings or DEFAULT_SERVINGS
        self.state = IDLE
        self.recipe = None          # validated recipe at its own (base) servings
        self.servings = None        # what the cook asked for; ingredients are scaled base -> this
        self.step = 0
        self.dish = ""
        self.source = ""            # claude | favorite | cache | saved
        self.msg = ""               # status line on the page ("Getting the recipe", errors)
        self.heard = ""             # an unknown short phrase, kept on screen
        self.last_cmd = clock()
        self.pending = None         # ("stop", until)
        self.task = None            # the background fetch
        self.ver = 0
        self._restore()

    # ------------------------------------------------------------ state
    def active(self) -> bool:
        self._expire()
        return self.state != IDLE

    def factor(self):
        if not self.recipe or not self.servings:
            return 1.0
        return self.servings / self.recipe["servings"]

    def _touch(self):
        self.ver += 1
        self.last_cmd = self.clock()
        self._persist()

    def _persist(self):
        if self.state in (IDLE, FETCHING):
            self.store.state_save({"state": IDLE, "ts": self.clock()})
            return
        self.store.state_save({"state": self.state, "recipe": self.recipe, "servings": self.servings,
                               "step": self.step, "source": self.source, "ts": self.last_cmd})

    def _restore(self):
        d = self.store.state_load()
        if not isinstance(d, dict) or d.get("state") in (None, IDLE, FETCHING):
            return
        r, _ = validate(d.get("recipe"))
        if r is None or self.clock() - float(d.get("ts", 0)) > IDLE_END_S:
            return
        self.recipe, self.state = r, d["state"] if d["state"] in (OVERVIEW, STEP, INGREDIENTS, DONE) else OVERVIEW
        self.servings = int(d.get("servings") or r["servings"])
        self.step = max(0, min(int(d.get("step") or 0), len(r["steps"]) - 1))
        self.source = d.get("source") or "saved"
        self.last_cmd = float(d.get("ts", self.clock()))
        self.log(f"cooking: resumed a recipe at step {self.step + 1} ({self.state})")

    def _expire(self):
        if self.state == IDLE or self.state == FETCHING:
            return
        if self.clock() - self.last_cmd > IDLE_END_S and not (self.timers and self.timers.list_running()):
            self.log("cooking: ended after 3 hours with no command")
            self._end()

    def _end(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.task = None
        self.state, self.recipe, self.servings, self.step = IDLE, None, None, 0
        self.msg = self.heard = ""
        self.pending = None
        self._touch()

    # ------------------------------------------------------------ the page
    def page_state(self) -> dict:
        self._expire()
        d = {"on": self.state != IDLE, "state": self.state, "ver": self.ver, "msg": self.msg, "heard": self.heard}
        if self.state == FETCHING:
            d["dish"] = self.dish
        if self.recipe and self.state != IDLE:
            r, f = self.recipe, self.factor()
            st = r["steps"][min(self.step, len(r["steps"]) - 1)]
            d.update(title=r["title"], servings=self.servings, total_minutes=r["total_minutes"],
                     source=self.source, step=self.step, steps_n=len(r["steps"]), step_text=st["text"],
                     ingredients=[{"amount": amount_text(scale_ingredient(i, f)), "item": i["item"],
                                   "note": i.get("note", "")} for i in r["ingredients"]])
            if st.get("timer_seconds"):
                d["step_timer"] = {"name": st.get("timer_name") or "step", "seconds": st["timer_seconds"]}
        d["timers"] = [{k: t[k] for k in ("id", "name", "end", "total", "state")}
                       for t in (self.timers.snapshot() if self.timers is not None else [])]
        return d

    # ------------------------------------------------------------ matching
    def match(self, text, vi=None, claude_q=None, ctx=None):
        """-> (intent, args) for a cooking phrase, else None (the caller routes it as before).
        vi: voice_commands' intent for the same text (timer phrases and alert acks stay with the timers).
        claude_q: the question after a 'Claude, ...' prefix (route()'s command), if any."""
        t = norm(text)
        if not t:
            return None
        self._expire()
        ctx = ctx or {}
        m = FORGET_RE.match(t)
        if m and not self.state == FETCHING:
            return "cook.forget", {"name": m.group(1)}
        m = START_RE.match(t)
        if m and not re.match(r"^(?:timer|the timer|it|this|that|for \w+.*)$", m.group(1)):
            dish = m.group(1).strip()
            n = word_int(m.group(2)) if m.group(2) else None
            if m.group(2) and n is None:        # "cook rice for dinner": part of the dish
                dish = f"{dish} for {m.group(2)}"
            return "cook.start", {"dish": dish, "servings": n}
        if t in ("start cooking", "let s cook", "lets cook", "cooking mode", "cooking"):
            return ("cook.repeat", {}) if self.state != IDLE else ("cook.what", {})
        if self.state == IDLE:
            return None
        # --- active from here
        if vi and (vi.startswith("timer.") or vi.startswith("spotify.sleep")):
            if not (vi == "timer.set" and TIMER_START_RE.match(t)):
                return None             # "set a rice timer for 15 minutes", "how long left", alert "stop"
        if ctx.get("timer_alert") and t in ("done", "okay", "ok", "stop", "thanks", "thank you", "got it"):
            return None
        if self.pending and self.pending[0] == "stop" and self.clock() < self.pending[1]:
            if YES_RE.match(t):
                return "cook.stop", {"confirmed": True}
            if NO_RE.match(t):
                return "cook.keep", {}
        if STOP_RE.match(t):
            return "cook.stop", {}
        if vi == "spotify.show_video" or VIDEO_RE.match(t):
            return "cook.no_video", {}
        if self.state == FETCHING:
            if t in ("cancel", "never mind", "stop", "forget it"):
                return "cook.stop", {"confirmed": True}
            return None
        if MUSIC_RE.search(t):
            return None                 # "next song", "skip the track": Spotify, as always
        if TIMER_START_RE.match(t):
            st = self._cur_step()
            if st and st.get("timer_seconds"):
                return "cook.timer", {}
            return None if vi else ("cook.timer", {})
        if t in NEXT_WORDS:
            return "cook.next", {}
        if t in START_WORDS:
            return ("cook.goto", {"n": 1}) if self.state in (OVERVIEW, DONE) or t in ("first step", "from the top",
                                                                                     "start from the beginning") \
                else ("cook.next", {}) if self.state == INGREDIENTS else ("cook.repeat", {})
        if t in BACK_WORDS:
            return "cook.back", {}
        if t in TO_STEP_WORDS:
            return "cook.step", {}
        if t in SHOW_WORDS:
            return "cook.show", {}
        if t in REPEAT_WORDS:
            return "cook.repeat", {}
        if t in ING_WORDS:
            return "cook.ingredients", {}
        m = GOTO_RE.match(t)
        if m:
            w = m.group(1) or m.group(2) or m.group(3)
            if w == "last":
                return "cook.goto", {"n": len(self.recipe["steps"]) if self.recipe else 1}
            n = word_int(w) if w != "first" else 1
            if n:
                return "cook.goto", {"n": n}
        if DOUBLE_RE.match(t):
            return "cook.scale", {"factor": 2.0}
        if HALF_RE.match(t):
            return "cook.scale", {"factor": 0.5}
        m = SCALE_RE.match(t)
        if m:
            n = word_int(m.group(1) or m.group(2))
            if n:
                return "cook.scale", {"servings": n}
        if SAVE_RE.match(t):
            return "cook.save", {}
        conv = conversion_answer(text, self.recipe, self.factor())
        if conv:
            return "cook.convert", {"answer": conv}
        q = claude_q or ""
        qt = norm(q) if q else t
        if SUB_RE.search(qt) or q:
            return "cook.ask", {"question": (q or text).strip()}
        m = HOW_MUCH_RE.match(t)
        if m and self.recipe:
            ing = find_ingredient(self.recipe, m.group(1))
            if ing:
                return "cook.how_much", {"item": ing["item"]}
        if re.match(r"^(?:what|how|can|could|should|is|do|does|why|when)\b", t) and \
                re.search(r"\b(?:convert|grams?|cups?|ounces?|tablespoons?|teaspoons?|celsius|fahrenheit|ml)\b", t):
            return "cook.ask", {"question": text.strip()}     # a conversion the local table cannot do safely
        if 1 <= len(t.split()) <= 3:
            close = difflib.get_close_matches(t, FUZZY_VOCAB, n=1, cutoff=0.75)
            if close:
                return "cook." + {"next": "next", "back": "back", "repeat": "repeat",
                                  "ingredients": "ingredients"}[FUZZY_VOCAB[close[0]]], {"fuzzy": t}
        return None

    def unknown_short(self, text):
        """A 1-3 word phrase that nothing else owned, while a recipe is open: keep it on screen and say how to
        go on (instead of sending 'nest' to Home Assistant). None when it does not apply."""
        t = norm(text)
        if self.state in (IDLE, FETCHING) or not 1 <= len(t.split()) <= 3:
            return None
        vocab = list(FUZZY_VOCAB) + sorted(NEXT_WORDS | BACK_WORDS | REPEAT_WORDS | ING_WORDS)
        if len(t.split()) > 1 and not difflib.get_close_matches(t, vocab, n=1, cutoff=0.6):
            return None             # "lights off": a real command for Home Assistant, not a misheard 'next'
        self.heard = t
        self.ver += 1
        return f"I heard {t}. Say next, back or repeat."

    # ------------------------------------------------------------ speech helpers
    def _cur_step(self):
        if not self.recipe:
            return None
        return self.recipe["steps"][min(self.step, len(self.recipe["steps"]) - 1)]

    def step_speech(self):
        st = self._cur_step()
        n = len(self.recipe["steps"])
        s = f"Step {self.step + 1}{' of ' + str(n) if self.step == 0 else ''}. {st['text']}"
        if not s.rstrip().endswith((".", "!", "?")):
            s += "."
        if st.get("timer_seconds"):
            s += f" Say start the timer for {_dur(st['timer_seconds'])}."
        if self.step == n - 1:
            s += " That is the last step."
        return s

    def overview_speech(self):
        r = self.recipe
        mins = f", about {r['total_minutes']} minutes" if r.get("total_minutes") else ""
        return f"{r['title']}, {self.servings} servings{mins}. Say ingredients, or say start."

    def ingredients_speech(self):
        f = self.factor()
        lines = [ing_line(scale_ingredient(i, f), spoken=True) for i in self.recipe["ingredients"]]
        out, used = [], 0
        head = f"{len(lines)} ingredients. "
        for i, ln in enumerate(lines):
            if used + len(ln) > 300:
                out.append(f"and {len(lines) - i} more on the screen")
                break
            out.append(ln)
            used += len(ln) + 2
        return head + ", ".join(out) + ". Say next to go on."

    # ------------------------------------------------------------ actions
    async def handle(self, intent, args, text=""):
        self.heard = ""
        if intent not in ("cook.stop", "cook.keep"):
            self.pending = None
        fn = getattr(self, "_do_" + intent.split(".", 1)[1], None)
        if fn is None:
            return ""
        try:
            reply = await fn(args)
        finally:
            self._touch()
        return reply

    async def button(self, cmd):
        """The page's touch bar. Same actions as the voice commands."""
        if cmd not in BUTTONS:
            return ""
        if cmd == "ack":
            if self.timers is not None:
                self.timers.ack()
            return ""
        if self.state in (IDLE, FETCHING):
            return ""
        return await self.handle({"next": "cook.next", "back": "cook.back", "repeat": "cook.repeat",
                                  "ingredients": "cook.ingredients", "start": "cook.goto"}[cmd],
                                 {"n": 1} if cmd == "start" else {})

    async def _do_what(self, a):
        return "What should we cook? Say, start cooking, and the dish."

    async def _do_start(self, a):
        dish = a["dish"]
        servings = a.get("servings") or self.default_servings
        servings = max(LIMITS["servings"][0], min(servings, LIMITS["servings"][1]))
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.dish, self.heard, self.msg = dish, "", ""
        fav = self.store.favorite_find(dish)
        if fav is not None:
            return await self._loaded(fav, servings, "favorite", opening=True)
        cached = self.store.cache_get(dish, servings)
        if cached is not None:
            return await self._loaded(cached, servings, "cache", opening=True)
        self.state, self.recipe, self.step = FETCHING, None, 0
        self.msg = f"Getting a recipe for {dish}"
        self.ver += 1
        await self._open()
        self.task = asyncio.ensure_future(self._fetch(dish, servings))
        return f"Getting a recipe for {dish}, about ten seconds."

    async def _open(self):
        if self.open_page is not None:
            try:
                await self.open_page()
            except Exception as e:
                self.log(f"cooking: page open failed {type(e).__name__}: {e}")

    async def _loaded(self, recipe, servings, source, opening=False):
        self.recipe, self.servings, self.source = recipe, servings, source
        self.state, self.step, self.msg = OVERVIEW, 0, ""
        if opening:
            await self._open()
        note = " From your saved recipes." if source == "favorite" else ""
        if source == "favorite" and has_amounts(recipe) and servings != recipe["servings"]:
            note += f" Some steps give amounts for {recipe['servings']}."
        return self.overview_speech() + note

    async def _call(self, path, payload, timeout):
        return await asyncio.to_thread(self.post, path, payload, timeout)

    async def _get_recipe(self, dish, servings, base=None):
        """One bridge call (it validates and retries once itself); validated here again. -> recipe or None."""
        payload = {"dish": dish, "servings": servings}
        if base is not None:
            payload["rescale"] = base
        try:
            res = await asyncio.wait_for(self._call("/api/recipe", payload, FETCH_TIMEOUT), FETCH_TIMEOUT + 2)
        except Exception as e:
            self.log(f"cooking: recipe fetch failed {type(e).__name__}: {e}")
            return None
        r, why = validate((res or {}).get("recipe"))
        if r is None:
            self.log(f"cooking: bridge gave no usable recipe ({(res or {}).get('error') or why})")
        return r

    async def _fetch(self, dish, servings):
        r = await self._get_recipe(dish, servings)
        if self.state != FETCHING or self.dish != dish:
            return                      # canceled or replaced meanwhile
        if r is None:
            self.state, self.msg = IDLE, f"Could not get a recipe for {dish}"
            self._touch()
            await self._speak("I could not get a usable recipe. Try again, or try another dish.")
            return
        try:
            self.store.cache_put(dish, servings, r)
        except OSError as e:
            self.log(f"cooking: cache write failed {e}")
        if r["servings"] != servings:   # the model picked its own count: scale to what was asked
            self.log(f"cooking: recipe came for {r['servings']}, asked {servings}")
        text = await self._loaded(r, servings, "claude")
        self._touch()
        await self._speak(text + " Recipe from Claude.")

    async def _speak(self, text):
        """Background speech (fetch done): waits while a command is heard or answered, at most 20 s."""
        for _ in range(80):
            if not self.busy():
                break
            await asyncio.sleep(0.25)
        if self.say is not None:
            try:
                await self.say(text)
            except Exception as e:
                self.log(f"cooking: say failed {type(e).__name__}: {e}")

    async def _do_stop(self, a):
        if self.state == IDLE:
            return "We are not cooking."
        running = self.timers.list_running() if self.timers is not None else []
        if running and not a.get("confirmed"):
            self.pending = ("stop", self.clock() + CONFIRM_S)
            n = len(running)
            return f"Stop cooking? {_count(n)} timer{'s are' if n != 1 else ' is'} still running."
        title = self.recipe["title"] if self.recipe else self.dish
        self._end()
        if self.close_page is not None:
            try:
                await self.close_page()
            except Exception as e:
                self.log(f"cooking: page close failed {type(e).__name__}: {e}")
        tail = " Your timers keep running." if running else ""
        return f"Stopped cooking {title}.{tail}" if title else f"Stopped cooking.{tail}"

    async def _do_keep(self, a):
        self.pending = None
        return "Okay, still cooking."

    async def _do_no_video(self, a):
        return "Not while cooking. Say stop cooking first."

    async def _do_next(self, a):
        if self.state == OVERVIEW:
            self.state, self.step = STEP, 0
            return self.step_speech()
        if self.state == INGREDIENTS:
            if self.ing_from == OVERVIEW:
                self.step = 0
            self.state = STEP
            return self.step_speech()
        if self.state == DONE:
            return "That was the last step. Say save this recipe, or stop cooking."
        if self.step >= len(self.recipe["steps"]) - 1:
            self.state = DONE
            return "That was the last step. Say save this recipe, or stop cooking."
        self.step += 1
        return self.step_speech()

    async def _do_back(self, a):
        if self.state == INGREDIENTS:
            self.state = STEP if self.ing_from == STEP else OVERVIEW
            return self.step_speech() if self.state == STEP else self.overview_speech()
        if self.state == DONE:
            self.state = STEP
            return self.step_speech()
        if self.state == OVERVIEW:
            return self.overview_speech()
        if self.step == 0:
            return "This is the first step. " + self.step_speech()
        self.step -= 1
        return self.step_speech()

    ing_from = OVERVIEW

    async def _do_step(self, a):
        if self.state in (INGREDIENTS, DONE):
            self.state = STEP
        if self.state == OVERVIEW:
            return self.overview_speech()
        return self.step_speech()

    async def _do_show(self, a):
        await self._open()          # after 'go home' or 'open Claude': the recipe page again
        return await self._do_repeat(a)

    async def _do_repeat(self, a):
        if self.state == OVERVIEW:
            return self.overview_speech()
        if self.state == INGREDIENTS:
            return self.ingredients_speech()
        if self.state == DONE:
            return "That was the last step. Say save this recipe, or stop cooking."
        return self.step_speech()

    async def _do_goto(self, a):
        n = len(self.recipe["steps"])
        k = int(a.get("n") or 1)
        if not 1 <= k <= n:
            return f"There are {n} steps."
        self.state, self.step = STEP, k - 1
        return self.step_speech()

    async def _do_ingredients(self, a):
        if self.state != INGREDIENTS:
            self.ing_from = STEP if self.state in (STEP, DONE) else OVERVIEW
        self.state = INGREDIENTS
        return self.ingredients_speech()

    async def _do_how_much(self, a):
        ing = find_ingredient(self.recipe, a["item"])
        if ing is None:
            return f"The recipe has no {a['item']}."
        if ing.get("qty") is None:
            return f"{ing['item'].capitalize()}: {ing.get('unit') or 'to taste'}."
        return f"{ing_line(scale_ingredient(ing, self.factor()), spoken=True)}."

    async def _do_timer(self, a):
        st = self._cur_step()
        if not st or not st.get("timer_seconds"):
            return "This step has no timer. Say, set a timer for ten minutes."
        if self.timers is None:
            return "Timers are off."
        t = self.timers.set(st["timer_seconds"], st.get("timer_name") or "step")
        return f"{self.timers._word(t)} set for {_dur(st['timer_seconds'])}."

    async def _do_save(self, a):
        if not self.recipe:
            return "There is no recipe to save."
        try:
            self.store.favorite_save(self.recipe)
        except OSError as e:
            self.log(f"cooking: save failed {e}")
            return "I could not save it."
        self.source = "saved" if self.source == "claude" else self.source
        return f"Saved {self.recipe['title']}. Next time say, start cooking {self.recipe['title']}."

    async def _do_forget(self, a):
        title = self.store.favorite_remove(a["name"])
        return f"Forgot the {title} recipe." if title else f"I have no saved {a['name']} recipe."

    async def _do_convert(self, a):
        return a["answer"]

    async def _do_scale(self, a):
        if not self.recipe:
            return ""
        if a.get("factor"):
            n = self.servings * a["factor"]
            n = int(round(n)) if n >= 1 else 1
        else:
            n = int(a["servings"])
        if not LIMITS["servings"][0] <= n <= LIMITS["servings"][1]:
            return f"I can scale from 1 to {LIMITS['servings'][1]} servings."
        if n == self.servings:
            return f"It is already for {n}."
        if not has_amounts(self.recipe):
            self.servings = n
            return f"Now for {n} servings. The amounts on the screen are updated."
        cached = self.store.cache_get(self.recipe["title"], n)
        if cached is not None:
            self.recipe, self.servings = cached, n
            return f"Now for {n} servings."
        r = await self._with_moment(self._get_recipe(self.recipe["title"], n, base=self.recipe))
        if r is None or len(r["steps"]) == 0:
            self.servings = n       # amounts in the list are still right; only the step text is not
            return (f"Now for {n} servings. The ingredient list is updated, but some steps still give "
                    f"amounts for {self.recipe['servings']}.")
        try:
            self.store.cache_put(self.recipe["title"], n, r)
        except OSError:
            pass
        self.step = min(self.step, len(r["steps"]) - 1)
        self.recipe, self.servings = r, n
        return f"Now for {n} servings."

    async def _with_moment(self, coro):
        """Await coro; if it is still running after MOMENT_AFTER seconds, say 'One moment.' meanwhile."""
        task = asyncio.ensure_future(coro)
        done, _ = await asyncio.wait({task}, timeout=MOMENT_AFTER)
        if not done and self.say is not None:
            try:
                await self.say("One moment.")
            except Exception:
                pass
        return await task

    async def _do_ask(self, a):
        q = a["question"][:300]
        ctx = {}
        if self.recipe:
            st = self._cur_step()
            ctx = {"title": self.recipe["title"], "servings": self.servings,
                   "step": st["text"] if self.state == STEP else "",
                   "ingredients": [ing_line(scale_ingredient(i, self.factor())) for i in self.recipe["ingredients"]]}

        async def ask():
            try:
                return await asyncio.wait_for(self._call("/api/recipe", {"question": q, "context": ctx},
                                                         ASK_TIMEOUT), ASK_TIMEOUT + 2)
            except Exception as e:
                self.log(f"cooking: question failed {type(e).__name__}: {e}")
                return None
        res = await self._with_moment(ask())
        ans = str((res or {}).get("answer") or "").strip()
        return ans[:400] if ans else "Sorry, I could not get an answer just now."


def _dur(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m:
        parts.append(f"{m} minute{'s' if m != 1 else ''}")
    if s and not h:
        parts.append(f"{s} second{'s' if s != 1 else ''}")
    return " ".join(parts) or "0 seconds"


def _count(n):
    return {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five"}.get(n, str(n))
