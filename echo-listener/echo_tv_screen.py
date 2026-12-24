#!/usr/bin/env python3
"""Read the TCL's screen over adb to spot a profile picker. Read-only: key presses stay in echo_tv.

Needs USB debugging left on at the TV. Any failure (debugging off, timeout, no match) returns False, so nothing is pressed.
Disney+: screen text. Prime: no text, so the top-left of a screenshot is compared with tv_refs/prime_picker.png.
A new profile picture or app redesign breaks the match until the reference is saved again.
The reference picture is not shipped (it shows your own profile names): save yours with
  adb -s TV exec-out screencap -p | magick png:- -crop 600x660+0+0 +repage tv_refs/prime_picker.png
Without it Prime Video's picker is never matched, and the reply asks for "TV okay" instead.
ECHO_TV_SCREEN=off turns it off. Tests: python3 test_tv_screen.py
"""
from __future__ import annotations

import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET

import echo_ocr

REFS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tv_refs")
SERIAL = os.environ.get("ECHO_TV_ADB", "192.0.2.31:5555")
PRIME_CROP = "600x660+0+0"
PRIME_MAX_RMSE = 0.03  # normalised 0..1
DISNEY_PROFILE = os.environ.get("ECHO_TV_DISNEY_PROFILE", "Access Profile's profile")   # the tile's accessibility label
PICKER_APPS = {"disney": "com.disney.disneyplus", "prime": "com.amazon.amazonvideo.livingroom"}
WAIT_S = 20


def enabled() -> bool:
    return os.environ.get("ECHO_TV_SCREEN", "on").strip().lower() not in ("0", "off", "false", "no")


def disney_picker(xml: str) -> bool:
    """True only for "Who's watching?" with our profile's tile focused."""
    try:
        nodes = [n.attrib for n in ET.fromstring(xml).iter("node")]
    except ET.ParseError:
        return False
    if not any(n.get("text") == "Who's watching?" for n in nodes):
        return False
    ours = {n.get("bounds") for n in nodes if n.get("content-desc") == DISNEY_PROFILE}
    return any(n.get("focused") == "true" and n.get("bounds") in ours for n in nodes)


def prime_picker(png: bytes) -> bool:
    if not png.startswith(b"\x89PNG"):
        return False
    try:
        r = subprocess.run(["magick", "compare", "-metric", "RMSE", "(", "png:-", "-crop", PRIME_CROP, "+repage", ")",
                            os.path.join(REFS, "prime_picker.png"), "null:"], input=png, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    m = re.search(rb"\(([0-9.e+-]+)\)", r.stderr)
    return bool(m) and r.returncode in (0, 1) and float(m.group(1)) <= PRIME_MAX_RMSE


class Screen:
    def __init__(self, serial=SERIAL, run=subprocess.run, sleep=time.sleep, log=None, ocr=None):
        self.serial, self.run, self.sleep, self.log = serial, run, sleep, log or (lambda m: None)
        self.ocr = ocr or echo_ocr.OCR(log=self.log)
        self.on_results = False

    def _adb(self, *args) -> bytes:
        return self.run(["adb", "-s", self.serial, *args], capture_output=True, timeout=15).stdout

    def _seen(self, app) -> bool:
        if app == "disney":
            self._adb("shell", "rm", "-f", "/sdcard/echo_ui.xml")  # never judge a stale dump
            self._adb("shell", "uiautomator", "dump", "/sdcard/echo_ui.xml")
            return disney_picker(self._adb("shell", "cat", "/sdcard/echo_ui.xml").decode("utf-8", "replace"))
        png = self._adb("exec-out", "screencap", "-p")
        return prime_picker(png[max(png.find(b"\x89PNG"), 0):])  # the TCL prints log lines before the PNG

    def stop_app(self, pkg) -> bool:
        """Cold start, so the key sequences begin from a known layout. False = adb is not working."""
        try:
            self.run(["adb", "connect", self.serial], capture_output=True, timeout=8)
            r = self.run(["adb", "-s", self.serial, "shell", "am", "force-stop", pkg], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"tv screen: {type(e).__name__}")
            return False
        return r.returncode == 0

    def read_text(self) -> str:
        """OCR of the current screen; "" when it cannot be captured (protected video) or read."""
        try:
            # raw + light gzip: 0.9 s on the onn; `screencap -p` spends 2.4 s just encoding PNG
            shot = self._adb("exec-out", "screencap | gzip -1")
            i = shot.find(b"\x1f\x8b\x08")
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"tv screen: {type(e).__name__}")
            return ""
        return " ".join(self.ocr.read(shot[i:]).split()) if i >= 0 else ""

    def wait_text(self, pattern, tries=8):
        """The screen text once it matches pattern (case ignored), else None."""
        for _ in range(tries):
            text = self.read_text()
            if re.search(pattern, text, re.I):
                return text
            self.sleep(2)
        return None

    def playing(self, pkg, tries=8):
        """(True, title or None) when pkg's media session reports state 3 (playing), else (False, None)."""
        for _ in range(tries):
            try:
                dump = self._adb("shell", "dumpsys", "media_session").decode("utf-8", "replace")
            except (OSError, subprocess.SubprocessError) as e:
                self.log(f"tv screen: {type(e).__name__}")
                return False, None
            for block in dump.split("package=")[1:]:
                if block.split()[:1] == [pkg] and re.search(r"state=PlaybackState \{state=(?:PLAYING\()?3\b", block):
                    m = re.search(r"description=([^,\n]+)", block)
                    title = m.group(1).strip() if m else None
                    return True, None if title in (None, "null", "PrimeVideo") else title
            self.sleep(2)
        return False, None

    def wait_picker(self, app) -> bool:
        """Poll until our profile picker is up, for at most about WAIT_S."""
        self.on_results = False  # set when Prime is already showing search results
        if app not in PICKER_APPS:
            return False
        try:
            self.run(["adb", "connect", self.serial], capture_output=True, timeout=8)
            end = time.monotonic() + WAIT_S
            for _ in range(WAIT_S // 2):
                # results first: the OCR read is quicker than the picker's PNG capture
                if app == "prime" and re.search(r"Top results", self.read_text(), re.I):
                    self.on_results = True
                    return False  # already past the picker: do not wait out WAIT_S
                if self._seen(app):
                    return True
                if time.monotonic() >= end:
                    break
                self.sleep(2)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"tv screen: {type(e).__name__}")
        return False
