#!/usr/bin/env python3
"""The container file: speech recognition stays in memory, so the first "hey jarvis" after quiet hours does not wait for the disk; and the wake word
model is the one the settings name."""
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "echo-ops/containers/wake-model"
SERVICES = yaml.safe_load((ROOT / "setup/templates/compose.yaml").read_text())["services"]


class Whisper(unittest.TestCase):
    def test_no_swap_and_room_for_the_model(self):
        w = SERVICES["whisper"]
        self.assertEqual(w["mem_limit"], w["memswap_limit"], "Docker: equal limits mean no swap")
        self.assertGreaterEqual(int(w["mem_limit"].removesuffix("g")), 2)


class WakeModel(unittest.TestCase):
    def test_the_setting_picks_a_folder_that_exists(self):
        w = SERVICES["openwakeword"]
        self.assertIn("${ECHO_ROOT:?}/echo-ops/containers/wake-model/${ECHO_WAKE_MODEL:-builtin}:/wake-model:ro", w["volumes"])
        self.assertEqual(w["command"][-2:], ["--custom-model-dir", "/wake-model"])
        self.assertEqual(list((MODELS / "builtin").glob("*.tflite")), [], "the default must stay the image's own model")
        self.assertEqual([p.name for p in (MODELS / "own").glob("*.tflite")], ["hey_jarvis.tflite"], "the listener asks for this name")


if __name__ == "__main__":
    unittest.main()
