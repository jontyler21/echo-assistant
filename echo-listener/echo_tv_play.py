#!/usr/bin/env python3
"""Start the top search result on the TCL. Every key press is gated on what OCR reads off the screen.

Fail closed: if the expected screen is not seen, nothing more is pressed. "Playing" means the app's Android media
session reports state 3. Netflix, Peacock, YouTube TV and Apple TV are not here on purpose.
ECHO_TV_PLAY=off turns it off. Tests: python3 test_tv_play.py
"""
from __future__ import annotations

import os
import re

# the OCR can drop a space ("RentHD"), so these do not insist on one
PRIME_BUY = re.compile(r"\$\s?\d|\b(rent|buy)(hd|uhd|sd|movie|season)?\b|subscri|free\s?trial|\bpurchase", re.I)
PRIME_PLAY = re.compile(r"\b(Resume|Play|Watch now|Continue watching)\b", re.I)
YOUTUBE_PICKER = os.environ.get("ECHO_TV_YOUTUBE_HANDLE", "@exampleprofile")  # the handle shows only under the highlighted profile
STEP_S = 1       # after a press whose result is read next
KEY_S = 0.3      # between arrow presses; a dropped one fails the next screen check
YOUTUBE_AD = re.compile(r"hold\s*for\s*ad\s*options", re.I)  # shown only under a highlighted sponsored result

# app: package, text proving the results screen, keys from there to the first result
APPS = {
    "prime": ("com.amazon.amazonvideo.livingroom", r"Top results", ("DPAD_RIGHT",) * 6 + ("DPAD_DOWN",)),
    "disney": ("com.disney.disneyplus", None, ("DPAD_RIGHT",) * 7),  # no header: wait for the query text
    "youtube": ("com.google.android.youtube.tv", r"Search results for", ()),
    "spotify": ("com.spotify.tv.android", r"Top Results", ("DPAD_DOWN", "DPAD_DOWN")),
}


def enabled() -> bool:
    return os.environ.get("ECHO_TV_PLAY", "on").strip().lower() not in ("0", "off", "false", "no")


def safe_to_play_prime(text: str) -> bool:
    return bool(PRIME_PLAY.search(text)) and not PRIME_BUY.search(text)


def play_top(app, query, screen, press, log=lambda m: None):
    """Returns (True, title or None) once the app is playing, else (False, None). press(key) sends one remote key."""
    pkg, marker, keys = APPS[app]
    if marker is None:
        words = re.findall(r"[a-z0-9]+", query.lower())
        if not words:
            return False, None
        marker = re.escape(words[0])

    send = press

    def press(key):  # one line per key: the journal timestamps show where a slow command spends its time
        log(f"tv play: {app} {key}")
        send(key)

    def ok():
        press("DPAD_CENTER")

    def stop(why):
        log(f"tv play: {app} stopped, {why}")
        return False, None

    if app == "youtube":  # one read serves the picker, results and ad checks; read again only after a press
        seen = screen.wait_text(rf"{marker}|{YOUTUBE_PICKER}")
        if seen and YOUTUBE_PICKER in seen:
            ok()
            seen = screen.wait_text(marker)
    elif app == "prime" and screen.on_results:  # the picker wait just read the results screen
        seen = True
    else:
        seen = screen.wait_text(marker)
    if not seen or (app == "youtube" and not re.search(marker, seen, re.I)):
        return stop("results screen not seen")
    for k in keys:
        press(k)
        screen.sleep(KEY_S)
    if keys:
        screen.sleep(STEP_S - KEY_S)  # let the focus settle before the OK
    if app == "youtube":
        for _ in range(2):  # never start an ad (the onn, 2026-12-04: first result was sponsored)
            if not YOUTUBE_AD.search(seen):
                break
            press("DPAD_RIGHT")
            screen.sleep(STEP_S)
            seen = screen.read_text()
        if YOUTUBE_AD.search(seen) or not re.search(marker, seen, re.I):
            return stop("highlighted result is an ad, or the results are gone")
        ok()
    elif app == "spotify":
        ok()
        playing = screen.playing(pkg, tries=3)  # a song result starts at once; a second OK would pause it
        if playing[0]:
            return playing
        if not screen.wait_text(r"Popular|Follow|Follower|Shuffle|Album|Playlist"):
            return stop("artist or album page not seen")
        ok()
    elif app == "disney":
        ok()
        if not screen.wait_text(r"\bDETAILS\b"):
            return stop("title page not seen")
        ok()
    elif app == "prime":
        ok()
        page = screen.wait_text(PRIME_PLAY.pattern)
        if not page or not safe_to_play_prime(page):
            return stop("no free Play button (never press on rent/buy/subscribe)")
        ok()
    playing = screen.playing(pkg)
    return playing if playing[0] else stop("media session never reported playing")
