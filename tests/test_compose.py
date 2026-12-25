#!/usr/bin/env python3
"""The container file: speech recognition stays in memory, so the first "hey jarvis" after quiet hours does not wait for the disk."""
import unittest
from pathlib import Path

import yaml

SERVICES = yaml.safe_load((Path(__file__).resolve().parents[1] / "setup/templates/compose.yaml").read_text())["services"]


class Whisper(unittest.TestCase):
    def test_no_swap_and_room_for_the_model(self):
        w = SERVICES["whisper"]
        self.assertEqual(w["mem_limit"], w["memswap_limit"], "Docker: equal limits mean no swap")
        self.assertGreaterEqual(int(w["mem_limit"].removesuffix("g")), 2)


if __name__ == "__main__":
    unittest.main()
