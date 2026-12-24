"""phone-remote: home commands (TV, shopping list, scenes) through the listener's own matchers.

Imports echo_tv and echo_lists from echo-listener/ read-only (nothing there is edited) and uses their
match functions and handlers, so a typed or spoken phrase does exactly what it does on the Echo.
Only the stateless, Home-Assistant-only intents are served here. Timers, reminders, cooking mode and the
agenda live inside the running listener (alerts, state file, Echo screen), so a second copy here could
double-ring or fight it: those still answer "works on the Echo itself".
The HA token is read lazily from the listener's private env file (mode 600) and never logged."""
import os

HA_URL = os.environ.get("ECHO_HA_URL", "http://127.0.0.1:8123")
ENV_FILE = os.path.expanduser(os.environ.get("ECHO_ENV_FILE", "~/.config/echo-listener/env"))


def ha_token() -> str:
    tok = os.environ.get("HA_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(ENV_FILE) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k.strip() == "HA_TOKEN":
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


class Home:
    """handle(text) -> (reply, label) or None when the text is not a home command."""

    def __init__(self, tv_mod, lists_mod, token_fn=ha_token, url=HA_URL, log=lambda m: None):
        self.tvm, self.lm, self.log = tv_mod, lists_mod, log
        self.tv = tv_mod.TV(lists_mod.HAClient(url, token_fn, timeout=12), log=log) if tv_mod else None
        self.lists = lists_mod.Lists(lists_mod.HAClient(url, token_fn), log=log) if lists_mod else None

    def handle(self, text):
        try:
            if self.tv is not None:
                i, a = self.tvm.match_tv(text)
                if i:
                    return self.tv.handle(i, a), "home:" + i
            if self.lists is not None:
                i, a = self.lm.match_list(text)
                if i:
                    r = self.lists.handle(i, a)
                    if r is not None:
                        return r, "home:" + i
                i, a = self.lm.match_scene(text)
                if i:
                    return self.lists.scene(a["scene"]), "home:" + i
        except Exception as e:      # HA down, no token...: say so, keep details out of the reply
            self.log(f"home: {type(e).__name__}")
            return "Sorry, Home Assistant did not answer.", "home:error"
        return None


def load(listener_dir, log=lambda m: None):
    """Import the listener's matchers read-only; None when they are not importable."""
    import importlib
    import sys
    if listener_dir not in sys.path:
        sys.path.insert(1, listener_dir)
    try:
        return Home(importlib.import_module("echo_tv"), importlib.import_module("echo_lists"), log=log)
    except Exception as e:  # noqa: BLE001
        log(f"home commands off: {type(e).__name__}")
        return None
