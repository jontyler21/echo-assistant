#!/usr/bin/env python3
"""Ask Claude Code a question and play the spoken reply on the Echo Show."""
import json
import os
import sys
import time
import urllib.request

import paho.mqtt.publish as mqtt_publish

BRIDGE = "http://127.0.0.1:5100"
MQTT_HOST = "localhost"
MQTT_PORT = 1883
MQTT_TOPIC = "wallpanel/mywallpanel/command"
WAV_PATH = "/config/www/claude_reply.wav"
WAV_URL = os.environ.get("ECHO_HA_LAN_URL", "http://192.0.2.20:8123").rstrip("/") + "/local/claude_reply.wav"


def post_json(path, payload, timeout):
    req = urllib.request.Request(
        BRIDGE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    return urllib.request.urlopen(req, timeout=timeout).read()


def main():
    command = " ".join(sys.argv[1:]).strip()
    if not command or command in ("unknown", "unavailable"):
        print("No command given", file=sys.stderr)
        sys.exit(1)

    try:
        text = json.loads(post_json("/api/command", {"prompt": command}, 55)).get(
            "result", "No response"
        )
    except Exception as e:
        text = f"Bridge error: {e}"

    speech = text.replace("\n", " ").replace("\r", " ")[:400]

    try:
        wav = post_json("/api/tts", {"text": speech}, 20)
        with open(WAV_PATH, "wb") as f:
            f.write(wav)
        msg = {"audio": "%s?t=%d" % (WAV_URL, time.time())}
        mqtt_publish.single(MQTT_TOPIC, json.dumps(msg), hostname=MQTT_HOST, port=MQTT_PORT)
    except Exception as e:
        print(f"Speech error: {e}", file=sys.stderr)

    print(text)


if __name__ == "__main__":
    main()
