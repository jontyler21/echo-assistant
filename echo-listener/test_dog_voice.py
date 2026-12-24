"""Dog voice commands, offline (no Echo, no MQTT, no audio): voice_commands.match routes the dog.*
phrases, and the listener's voice_intent answers honestly whether dogwatch runs or not.
dogwatch may be stopped on purpose, so with no
/status the listener must NOT claim it paused or resumed anything, and must not publish to MQTT.
Run: python3 -E -s test_dog_voice.py   (added 2026-11-25, dog watcher stabilization)"""
import asyncio
import os
import sys
import unittest

os.environ["ECHO_MEM"] = "0"
os.environ["ECHO_DUCK"] = "0"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import echo_listener as L  # noqa: E402
import voice_commands as vc  # noqa: E402

ROUTES = {
    "pause the dog watcher": "dog.pause", "stop watching the dog": "dog.pause",
    "turn on the dog watcher": "dog.resume", "watch the dog": "dog.resume",
    "turn on person detection": "dog.person_detection", "mute the dog alerts": "dog.quiet",
    "calibrate the bed": "dog.calibrate", "is it too dark for the dog camera": "dog.dark",
    "show me the dog": "dog.show", "take a picture of the dog": "dog.snapshot",
    "tell me when the dog gets off the bed": "dog.alert", "cancel the dog alert": "dog.alert_cancel",
    "where is the dog": "dog.where", "is the dog on the bed": "dog.on_bed",
}


class VS:
    def __init__(self):
        self.states = []

    def set(self, state, **kw):
        self.states.append(state)


def run_intent(intent, status):
    """voice_intent with http_get / mqtt_publish / say stubbed; returns (reply, mqtt calls)."""
    li = L.Listener.__new__(L.Listener)
    li.vs, said, pubs = VS(), [], []

    async def say(text, **kw):
        said.append(text)
    li.say = say
    old_get, old_pub = L.http_get, L.mqtt_publish

    def http_get(url, timeout):
        if status is None:
            raise ConnectionRefusedError(111, "Connection refused")
        return status
    L.http_get, L.mqtt_publish = http_get, lambda *a: pubs.append(a)
    try:
        asyncio.run(li.voice_intent(intent, {}, "test"))
    finally:
        L.http_get, L.mqtt_publish = old_get, old_pub
    return said[-1], pubs


class T(unittest.TestCase):
    def test_routes(self):
        for text, want in ROUTES.items():
            self.assertEqual(vc.match(text)[0], want, text)

    def test_listener_handles_the_phase1_dog_intents(self):
        for i in ("dog.pause", "dog.resume", "dog.where", "dog.dark", "dog.on_bed"):
            self.assertIn(i, L.VOICE_INTENTS)

    def test_dogwatch_off_no_false_claims(self):
        for intent in ("dog.pause", "dog.resume", "dog.where", "dog.dark"):
            reply, pubs = run_intent(intent, None)
            self.assertEqual(reply, vc.DOG_OFF_REPLY, intent)
            self.assertEqual(pubs, [], intent)

    def test_dogwatch_on_pause_resume_post(self):
        st = {"paused": False, "camera_ok": True, "state": {}, "luma": 80}
        posts, old = [], L.post_json
        L.post_json = lambda url, payload, timeout=4: posts.append((url, payload))
        try:
            reply, pubs = run_intent("dog.pause", st)
            self.assertEqual(pubs, [])
            self.assertEqual(posts[-1][0], L.DOGWATCH + "/watch")
            self.assertEqual(posts[-1][1], {"on": False})
            self.assertTrue(reply.startswith("Dog watching paused"))
            reply, pubs = run_intent("dog.resume", st)
            self.assertEqual(posts[-1][1], {"on": True})
            self.assertEqual(reply, "Watching the dog again.")
        finally:
            L.post_json = old

    def test_off_reply_is_prewarmed(self):
        self.assertIn(vc.DOG_OFF_REPLY, L.TTS_PREWARM)


if __name__ == "__main__":
    unittest.main()
