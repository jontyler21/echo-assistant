#!/usr/bin/env python3
"""The guides: every link inside this project leads somewhere, every picture has a description and says that it is simulated, and every
setup command they name exists. No network. Run: python3 -E -s test_docs.py"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [ROOT / n for n in ("README.md", "CHANGELOG.md", "THIRD_PARTY.md")] + sorted((ROOT / "docs").glob("*.md"))
LINK = re.compile(r"(!?)\[((?:!\[[^\]]*\]\([^)]*\)|[^\[\]])*)\]\(([^)\s]+)\)")


def prose(page):
    """The page without its code blocks and `code`, where brackets mean something else."""
    text = re.sub(r"(?ms)^ {0,3}```.*?^ {0,3}```", "", page.read_text(encoding="utf-8"))
    return re.sub(r"`[^`\n]*`", lambda m: re.sub(r"[\[\]()]", "", m.group()), text)


def anchors(page):
    """The names GitHub gives the headings of a page."""
    found = set()
    for title in re.findall(r"(?m)^#{1,6} (.+)$", page.read_text(encoding="utf-8")):
        name = re.sub(r"[^\w\- ]", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title).lower()).replace(" ", "-")
        n, base = 0, name
        while name in found:
            n += 1
            name = f"{base}-{n}"
        found.add(name)
    return found


class Guides(unittest.TestCase):
    def test_links_inside_the_project_lead_somewhere(self):
        seen = 0
        for page in PAGES:
            for _image, _text, target in LINK.findall(prose(page)):
                if re.match(r"[a-z]+:", target):
                    continue
                path, _, anchor = target.partition("#")
                to = (page.parent / path).resolve() if path else page
                with self.subTest(page=page.name, target=target):
                    self.assertTrue(to.exists() and to.is_relative_to(ROOT))
                    if anchor:
                        self.assertIn(anchor, anchors(to))
                seen += 1
        self.assertGreater(seen, 20)

    def test_pictures_are_described_and_called_simulated(self):
        pictures = [(p.name, alt) for p in PAGES for image, alt, _target in LINK.findall(prose(p)) if image]
        self.assertGreaterEqual(len(pictures), 4)
        for page, alt in pictures:
            with self.subTest(page=page, alt=alt):
                self.assertGreater(len(alt), 30)
                self.assertIn("simulated", alt.lower())

    def test_the_setup_commands_exist(self):
        usage = subprocess.run([sys.executable, "-E", "-s", str(ROOT / "setup" / "echo_setup.py"), "--help"], capture_output=True, text=True, timeout=30)
        known = set(re.search(r"\{([a-z,-]+)\}", usage.stdout).group(1).split(","))
        named = {c for p in PAGES for c in re.findall(r"python3 setup/echo_setup\.py ([a-z-]+)", p.read_text(encoding="utf-8"))}
        self.assertGreater(len(named), 7)
        self.assertLessEqual(named, known)


if __name__ == "__main__":
    unittest.main()
