#!/usr/bin/env python3
"""Publish a message to the MQTT broker via paho-mqtt.

Usage: mqtt_pub.py <topic> <message>
"""
import sys

import paho.mqtt.publish as mqtt_publish


def main():
    if len(sys.argv) < 3:
        print("Usage: mqtt_pub.py <topic> <message>", file=sys.stderr)
        sys.exit(1)
    topic = sys.argv[1]
    message = sys.argv[2]
    mqtt_publish.single(topic, message, hostname="localhost", port=1883)


if __name__ == "__main__":
    main()
