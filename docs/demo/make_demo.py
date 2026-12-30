#!/usr/bin/env python3
"""Makes the pictures in docs/demo: the Echo's own pages, running here in Chrome, with made-up data.

What is real: the pages in web/, the bridge behind them (ha-scripts/claude_bridge.py), and the code that understands the phrases and words
the answers (echo-listener/). What is not: there is no Echo, no microphone and no sound. The weather, the headlines, the song and the recipe
are invented here, and the strip below the screen was added for the pictures. Nothing outside this computer is contacted.

    python3 docs/demo/make_demo.py            # writes demo.webp, home.webp, note.webp and cooking.webp next to this file

Needs aiohttp, openssl, ffmpeg with libwebp, and Chrome or Chromium (or set CHROME to its program). The pages are drawn for the Roboto font.
The pace is made for watching: it does not show how fast a real installation answers, and getting a real recipe takes about ten seconds.
It listens only on 127.0.0.77, so an assistant that is installed on the same computer is neither used nor disturbed.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import datetime as dt
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import aiohttp
from aiohttp import web

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
HOST, PORT = "127.0.0.77", 8443                 # the pages expect port 8443; this loopback address keeps clear of a real installation
SITE = f"https://{HOST}:{PORT}"
SCREEN = (960, 480)                             # the Echo Show 5
STRIP = 92                                      # height of the strip below the screen
FPS = 6
NOW = dt.datetime(2026, 10, 17, 17, 24, tzinfo=dt.timezone.utc)       # the day in the pictures: a Saturday, shortly before sunset
WAKE, NAME = "Okay Nocti", "Nocti"

HEADLINES = (
    "Example headline: a new telescope takes its first picture",
    "Example headline: city library opens a room for repairing things",
    "Example headline: why some birds sing before sunrise",
    "Example headline: a faster way to recycle old batteries",
    "Example headline: volunteers count butterflies in the park",
    "Example headline: rain is expected tomorrow afternoon",
)
RECIPE = {
    "title": "Tomato Pasta", "servings": 2, "total_minutes": 20,
    "ingredients": [{"qty": 0.5, "unit": "pound", "item": "spaghetti"}, {"qty": 2, "unit": "cups", "item": "crushed tomatoes"},
                    {"qty": 2, "unit": "cloves", "item": "garlic"}, {"qty": 2, "unit": "tablespoons", "item": "olive oil"},
                    {"qty": None, "unit": "", "item": "salt", "note": "to taste"}],
    "steps": [{"text": "Boil the spaghetti in salted water.", "timer_seconds": 540, "timer_name": "pasta"},
              {"text": "Warm the olive oil and garlic in a pan, then add the tomatoes and let them simmer."},
              {"text": "Drain the spaghetti, toss it in the sauce, and serve."}]}
COVER = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" fill="#274060"/>'
         '<circle cx="50" cy="58" r="26" fill="#F2A65A"/><rect y="58" width="100" height="42" fill="#1B2C44"/></svg>')
STAGE = f"""<!DOCTYPE html><html lang="en"><meta charset="utf-8"><title>Simulated</title><style>
*{{margin:0;box-sizing:border-box}} body{{width:{SCREEN[0]}px;height:{SCREEN[1] + STRIP}px;background:#0B0D12;overflow:hidden;font-family:Roboto,Arial,sans-serif}}
iframe{{display:block;border:0;width:{SCREEN[0]}px;height:{SCREEN[1]}px}}
#strip{{height:{STRIP}px;padding:12px 20px;color:#F4F1EA;font-size:22px;line-height:32px;position:relative;border-top:2px solid #2A2F3A}}
#strip b{{display:inline-block;width:76px;font-weight:500;color:#8FB8FF}} #strip .j b{{color:#F3BE7A}}
#strip div{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;height:32px}} #strip .y{{padding-right:380px}}
#sim{{position:absolute;right:20px;top:12px;font-size:16px;color:#B9BFCC}}
</style><iframe id="screen" src="about:blank"></iframe><div id="strip"><div class="y"><b>You</b><span id="you"></span></div>
<div class="j"><b>{NAME}</b><span id="answer"></span></div><p id="sim">Simulated: real screens, made-up data, no Echo</p></div></html>"""


def shifted_clock(offset_ms):
    """Script for every page: its clock starts at NOW and runs on normally."""
    return ("(function(){var R=Date,o=%d;function D(){if(!(this instanceof D))return new R(R.now()+o).toString();"
            "return arguments.length?new (Function.prototype.bind.apply(R,[null].concat([].slice.call(arguments)))):new R(R.now()+o)}"
            "D.now=function(){return R.now()+o};D.parse=R.parse;D.UTC=R.UTC;D.prototype=R.prototype;window.Date=D})()" % offset_ms)


def free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def forecast():
    """Dry today, rain tomorrow from 14:00: hourly and daily, as Home Assistant gives them."""
    start = NOW.replace(minute=0)
    hours = []
    for i in range(48):
        t = start + dt.timedelta(hours=i)
        wet = t.date() > NOW.date() and 14 <= t.hour < 18
        hours.append({"datetime": t.isoformat(), "condition": "rainy" if wet else "partlycloudy", "temperature": 54 if wet else 61,
                      "precipitation": 0.1 if wet else 0.0, "wind_speed": 7, "humidity": 55})
    days = [{"datetime": (NOW.replace(hour=12, minute=0) + dt.timedelta(days=i)).isoformat(), "condition": "rainy" if i == 1 else "partlycloudy",
             "temperature": 57 if i == 1 else 64, "templow": 49, "precipitation": 0.4 if i == 1 else 0.0, "wind_speed": 8, "humidity": 55} for i in range(6)]
    return hours, days


CURRENT = {"condition": "partlycloudy", "temperature": 61, "humidity": 55, "wind_speed": 7}


def home_states():
    """What nginx gets from Home Assistant for the home page."""
    return [
        {"entity_id": "weather.home", "state": CURRENT["condition"], "attributes": {"temperature": CURRENT["temperature"]}},
        {"entity_id": "climate.living_room", "state": "heat", "attributes": {"current_temperature": 70, "current_humidity": 44, "temperature": 70}},
        {"entity_id": "climate.bedroom", "state": "heat", "attributes": {"current_temperature": 67, "current_humidity": 47, "temperature": 66}},
        {"entity_id": "sun.sun", "state": "above_horizon", "attributes": {
            "next_rising": (NOW + dt.timedelta(hours=13, minutes=52)).isoformat(), "next_setting": (NOW + dt.timedelta(minutes=48)).isoformat()}}]


class Site:
    """What nginx and Home Assistant do in an installation: the pages, their data, and the way to the bridge."""

    def __init__(self, bridge_port, session):
        self.bridge, self.session = f"http://127.0.0.1:{bridge_port}/", session
        self.song_from = time.time() - 74

    def app(self):
        app = web.Application()
        app.router.add_get("/stage", lambda _r: web.Response(text=STAGE, content_type="text/html"))
        app.router.add_get("/ha/dash", lambda _r: web.json_response(home_states()))
        app.router.add_get("/local/news.json", self.news)
        app.router.add_get("/local/echo-config.js", self.config)
        app.router.add_get("/bridge/api/now_playing", self.song)
        app.router.add_get("/bridge/cover.svg", lambda _r: web.Response(text=COVER, content_type="image/svg+xml"))
        app.router.add_route("*", "/bridge/{path:.*}", self.to_bridge)
        app.router.add_static("/local/", ROOT / "web")
        return app

    async def news(self, _request):
        ts = int(NOW.timestamp())
        return web.json_response({"updated": ts - 540, "items": [{"title": t, "tag": "", "source": "Example", "ts": ts - 3600} for t in HEADLINES]})

    async def config(self, _request):
        rooms = [{"entity": "climate.living_room", "label": "Living room"}, {"entity": "climate.bedroom", "label": "Bedroom"}]
        return web.Response(text="window.ECHO_CONFIG = " + json.dumps({"weather": "weather.home", "climate": rooms}), content_type="text/javascript")

    async def song(self, request):
        if request.query.get("since") == "1":
            await asyncio.sleep(min(float(request.query.get("wait", "0")), 25))
        return web.json_response({"seq": 1, "state": "playing", "title": "Example Song", "artist": "The Placeholders", "art": "cover.svg",
                                  "progress_ms": int((time.time() - self.song_from) * 1000), "duration_ms": 214000, "paused_for_s": 0})

    async def to_bridge(self, request):
        headers = {k: v for k, v in request.headers.items() if k in ("Content-Type", "Origin")}
        try:
            async with self.session.request(request.method, self.bridge + request.match_info["path"], params=request.query,
                                            data=await request.read(), headers=headers) as r:
                return web.Response(status=r.status, body=await r.read(), content_type=r.content_type)
        except aiohttp.ClientConnectionError:
            return web.Response(status=502)


class Browser:
    """One Chrome page, over its DevTools connection."""

    def __init__(self, ws):
        self.ws, self.n, self.waiting = ws, 0, {}
        self.reader = asyncio.create_task(self.read())

    async def read(self):
        async for m in self.ws:
            d = json.loads(m.data)
            if d.get("id") in self.waiting:
                self.waiting.pop(d["id"]).set_result(d)
        for f in self.waiting.values():
            f.set_exception(RuntimeError("Chrome closed the connection"))

    async def __call__(self, method, **params):
        self.n += 1
        self.waiting[self.n] = f = asyncio.get_running_loop().create_future()
        await self.ws.send_json({"id": self.n, "method": method, "params": params})
        d = await asyncio.wait_for(f, 30)
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error'].get('message')}")
        return d["result"]

    async def js(self, code):
        r = await self("Runtime.evaluate", expression=code, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(f"page script failed: {r['exceptionDetails'].get('text')}: {code[:80]}")
        return r["result"].get("value")

    async def until(self, code, what):
        for _ in range(100):
            with contextlib.suppress(RuntimeError):            # the frame may just be changing pages
                if await self.js(code):
                    return
            await asyncio.sleep(0.1)
        raise RuntimeError(f"the page never showed {what}")


@contextlib.contextmanager
def program(*cmd, env=None):
    """A program that is stopped again, with its children, whatever happens."""
    p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        yield p
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


async def answers(session, url, what):
    for _ in range(150):
        with contextlib.suppress(aiohttp.ClientError, OSError):
            async with session.get(url) as r:
                return await r.json(content_type=None)
        await asyncio.sleep(0.1)
    raise RuntimeError(f"{what} did not start")


class Listener:
    """Stands in for echo_listener.py: takes typed words instead of sound, answers with the same code, and tells the bridge the same things."""

    def __init__(self, session, port, tmp, browser):
        sys.path.insert(0, str(ROOT / "echo-listener"))
        import cooking
        import echo_notes
        import echo_timers
        import echo_weather
        import voice_commands
        self.notes, self.weather, self.commands = echo_notes, echo_weather, voice_commands
        self.session, self.url, self.tmp, self.browser = session, f"http://127.0.0.1:{port}/api/", tmp, browser
        self.timers = echo_timers.TimerManager(path=str(tmp / "timers.json"))
        self.cook = cooking.Cooking(timers=self.timers, post=lambda _path, _body, _timeout: {"recipe": RECIPE}, open_page=lambda: self.open("cooking.html"))
        self.tasks = [asyncio.create_task(self.push_kitchen()), asyncio.create_task(self.watch_taps()), asyncio.create_task(self.beat())]

    async def post(self, path, body):
        async with self.session.post(self.url + path, json=body) as r:
            r.raise_for_status()

    async def state(self, state, **kw):
        await self.post("voice_state", dict(kw, state=state))

    async def beat(self):
        while True:
            await self.post("voice_state", {"state": "idle", "heartbeat": True})
            await asyncio.sleep(15)

    async def push_kitchen(self):
        last = None
        while True:
            now = self.cook.page_state()
            if now != last:
                await self.post("kitchen", {"state": now})
                last = now
            await asyncio.sleep(0.2)

    async def watch_taps(self):
        """The Talk button is on the page only while somebody waits for its taps."""
        while True:
            async with self.session.get(self.url + "voice_tap", params={"since": "0", "wait": "10"}) as r:
                await r.read()
            await asyncio.sleep(0.2)

    async def open(self, page):
        await self.browser.js(f"document.getElementById('screen').src='/local/{page}'")
        await self.browser.until(f"document.getElementById('screen').contentWindow.location.pathname==='/local/{page}' && "
                                 "!!document.getElementById('screen').contentWindow.__voiceOverlayState", page)

    async def answer(self, text):
        """The same order as in echo_listener.py for these phrases: notes, cooking, weather, timers."""
        intent, args = self.notes.match(text)
        if intent:
            return self.notes.handle(intent, args, path=str(self.tmp / "notes.json"))
        vi, va = self.commands.match(text)
        hit = self.cook.match(text, vi=vi, ctx=self.timers.ctx())
        if hit:
            return await self.cook.handle(*hit, text)
        q = self.weather.parse(text)
        if q is not None:
            return self.weather.answer(q, NOW, CURRENT, *forecast())
        if vi and vi.startswith("timer."):
            return self.timers.handle(vi, va)
        raise RuntimeError(f"nothing in echo-listener understood {text!r}")

    async def strip(self, you, answer):
        await self.browser.js(f"document.getElementById('you').textContent={json.dumps(you)};document.getElementById('answer').textContent={json.dumps(answer)}")

    async def turn(self, text, wake=True, hold=2.8):
        """One request, at the pace of a real one."""
        said = f"{WAKE}, {text[0].lower() + text[1:]}" if wake else text
        if wake:
            await self.strip(f"{WAKE} …", "")
            await self.state("wake")
            await asyncio.sleep(0.6)
        await self.state("listening")
        await asyncio.sleep(0.5)
        await self.strip(said, "")
        await asyncio.sleep(1.5)
        await self.state("thinking", text=text)
        await asyncio.sleep(0.7)
        reply = await self.answer(text)
        await self.strip(said, reply)
        await self.state("speaking", hint=reply)
        await asyncio.sleep(hold)
        await self.state("idle")
        return reply


class Camera:
    def __init__(self, browser, folder):
        self.browser, self.folder, self.frames, self.on = browser, folder, [], False

    async def shot(self, height=SCREEN[1] + STRIP):
        r = await self.browser("Page.captureScreenshot", format="png", clip={"x": 0, "y": 0, "width": SCREEN[0], "height": height, "scale": 1})
        return base64.b64decode(r["data"])

    async def film(self):
        self.on, due = True, time.monotonic()
        while self.on:
            p = self.folder / f"{len(self.frames):05d}.png"
            at = time.monotonic()
            p.write_bytes(await self.shot())
            self.frames.append((at, p))
            due = max(due + 1 / FPS, time.monotonic())
            await asyncio.sleep(due - time.monotonic())

    def develop(self, out):
        """The frames at the times they were taken. Equal ones in a row become one, which keeps the file small."""
        end, kept = self.frames[-1][0] + 1.5, []
        for at, p in self.frames:
            if not kept or p.read_bytes() != kept[-1][1].read_bytes():
                kept.append((at, p))
        lines = ["ffconcat version 1.0"]
        for (at, p), after in zip(kept, [a for a, _ in kept[1:]] + [end]):
            lines += [f"file '{p.name}'", f"duration {after - at:.3f}"]
        (self.folder / "list.txt").write_text("\n".join(lines) + "\n")
        ffmpeg("-f", "concat", "-i", self.folder / "list.txt", "-fps_mode", "passthrough", "-c:v", "libwebp_anim", "-quality", "62", "-compression_level", "4", "-loop", "0", out)


def ffmpeg(*args):
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("ffmpeg: " + r.stderr.strip()[-400:])


async def story(browser, listener, camera, out):
    """What happens in the pictures."""
    async def still(name):
        png = camera.folder / f"{name}.png"
        png.write_bytes(await camera.shot(SCREEN[1]))
        ffmpeg("-i", png, "-c:v", "libwebp", "-quality", "82", out / f"{name}.webp")

    await listener.open("dashboard.html")
    await browser.until("(function(d){return !!(d.querySelectorAll('.news-item').length&&d.querySelector('.np-art img')&&d.querySelector('.vo-mic-show'))})"
                        "(document.getElementById('screen').contentDocument)", "the home page's data")
    await asyncio.sleep(2)                    # the weather picture fades in
    await still("home")
    film = asyncio.create_task(camera.film())
    try:
        await asyncio.sleep(1.2)
        print("weather:", await listener.turn("Do I need an umbrella tomorrow?"))
        await asyncio.sleep(1)
        print("note:   ", await listener.turn("Leave a note, soup is in the fridge"))
        await asyncio.sleep(1.5)
        await still("note")
        print("recipe: ", await listener.turn("Start cooking tomato pasta", hold=2.2))
        await asyncio.sleep(0.6)
        print("step:   ", await listener.turn("Start", wake=False, hold=3))
        print("timer:  ", await listener.turn("Start the timer", wake=False, hold=2.4))
        await asyncio.sleep(3)
        await still("cooking")
    finally:
        camera.on = False
        await film


async def make(out):
    chrome = os.environ.get("CHROME") or next((c for c in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser") if shutil.which(c)), None)
    missing = [p for p in ("openssl", "ffmpeg") if not shutil.which(p)] + ([] if chrome else ["Chrome or Chromium"])
    if missing:
        raise RuntimeError("missing: " + ", ".join(missing))
    out.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="echo-demo-")))
        os.environ.update(ECHO_KITCHEN_DIR=str(tmp / "kitchen"), ECHO_TIMERS_FILE=str(tmp / "timers.json"))       # never this user's own
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=echo-demo", "-addext", f"subjectAltName=IP:{HOST}",
                        "-keyout", tmp / "key.pem", "-out", tmp / "cert.pem"], check=True, capture_output=True)
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(tmp / "cert.pem", tmp / "key.pem")
        bridge, voice, debug = free_port(), free_port(), free_port()
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp), "BRIDGE_SESSIONS": "off", "BRIDGE_CLAUDE": "off", "BRIDGE_ALLOWED_ORIGINS": SITE,
               "ECHO_NOTES_FILE": str(tmp / "notes.json"), "CLAUDE_BIN": "/bin/false"}
        stack.enter_context(program(sys.executable, ROOT / "ha-scripts" / "claude_bridge.py", str(bridge), str(voice), env=env))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
            await answers(session, f"http://127.0.0.1:{bridge}/api/notes", "the bridge")
            runner = web.AppRunner(Site(bridge, session).app(), shutdown_timeout=1)
            await runner.setup()
            tasks = []
            try:
                await web.TCPSite(runner, HOST, PORT, ssl_context=tls).start()
                stack.enter_context(program(chrome, "--headless=new", f"--remote-debugging-port={debug}", f"--user-data-dir={tmp / 'chrome'}", "--no-first-run",
                                            "--ignore-certificate-errors", "--no-proxy-server", "--hide-scrollbars", "--force-color-profile=srgb", "about:blank",
                                            env={**os.environ, "TZ": "UTC"}))
                pages = await answers(session, f"http://127.0.0.1:{debug}/json/list", "Chrome")
                async with session.ws_connect(next(p for p in pages if p["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                    browser = Browser(ws)
                    tasks.append(browser.reader)
                    await browser("Emulation.setDeviceMetricsOverride", width=SCREEN[0], height=SCREEN[1] + STRIP, deviceScaleFactor=1, mobile=False)
                    await browser("Page.enable")
                    await browser("Page.addScriptToEvaluateOnNewDocument", source=shifted_clock(int((NOW.timestamp() - time.time()) * 1000)))
                    await browser("Page.navigate", url=SITE + "/stage")
                    await browser.until("!!document.getElementById('sim')", "the stage")
                    frames = tmp / "frames"
                    frames.mkdir()
                    listener, camera = Listener(session, voice, tmp, browser), Camera(browser, frames)
                    tasks += listener.tasks
                    await story(browser, listener, camera, out)
                    broken = [t.exception() for t in listener.tasks if t.done()]
                    if broken:
                        raise RuntimeError(f"the stand-in for the listener stopped: {broken[0]}")
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await runner.cleanup()
        camera.develop(out / "demo.webp")
    for p in sorted(out.glob("*.webp")):
        print(f"{p.stat().st_size / 1024:7.0f} KB  {p}")


def main():
    ap = argparse.ArgumentParser(description="Make the pictures in docs/demo from the Echo's own pages and made-up data.")
    ap.add_argument("--out", type=Path, default=HERE, help="folder for the pictures (default: next to this program)")
    try:
        asyncio.run(make(ap.parse_args().out.resolve()))
    except (RuntimeError, OSError, subprocess.CalledProcessError) as e:
        sys.exit(f"make_demo: {e}")


if __name__ == "__main__":
    main()
