"""Voice for the camera: "privacy mode on/off" (the lens cover, the camera's own privacy switch in Home Assistant).
It replaces the old meaning of "privacy mode" (pause the dog watcher). Questions about the dog ("is the dog in view", "where's the dog")
are the existing dog.* intents, answered from the dog-camera service. ECHO_DOGCAM=off turns this off."""
import os
import re

PRIVACY = os.environ.get("ECHO_DOGCAM_PRIVACY", "switch.camera_1_privacy_mode")

_P = r"^(?:(?:hey )?jarvis[,.]? )?(?:please |can you |could you )?"
_PRIV = r"(?:(?:the |my )?(?:living room |dog )?camera )?privacy(?: mode)?"
_ON = re.compile(_P + r"(?:(?:turn on|enable|start|switch on|activate|put on)(?: the)? " + _PRIV + r"|" + _PRIV + r" on|cover the (?:dog |living room )?camera"
                 r"|(?:turn|switch) " + _PRIV + r" on)[.?!]*$", re.I)
_OFF = re.compile(_P + r"(?:(?:turn off|disable|end|stop|switch off|deactivate|take off)(?: the)? " + _PRIV + r"|" + _PRIV + r" off|uncover the (?:dog |living room )?camera"
                  r"|(?:turn|switch) " + _PRIV + r" off)[.?!]*$", re.I)


def enabled():
    return os.environ.get("ECHO_DOGCAM", "on").lower() not in ("off", "0", "false", "no")


def match(text):
    """('privacy', {'on': bool}) or (None, None). "Is the dog in view" is the existing dog.* voice intents, now fed by dog-camera."""
    t = " ".join((text or "").split())
    if _OFF.match(t):
        return "privacy", {"on": False}
    if _ON.match(t):
        return "privacy", {"on": True}
    return None, None


def handle(intent, args, ha):
    """The spoken reply. ha: .state(entity) -> {'state'}, .service(domain, service, data)."""
    if intent == "privacy":
        want = "turn_on" if args["on"] else "turn_off"
        try:
            ha.service("switch", want, {"entity_id": PRIVACY})
        except Exception:      # noqa: BLE001
            return "Sorry, the camera did not answer."
        return "Privacy mode is on. The camera lens is covered." if args["on"] else "Privacy mode is off. The camera is watching again."
    return None
