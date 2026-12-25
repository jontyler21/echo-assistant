#!/usr/bin/env python3
"""The rule: nobody can search or read a notes vault from the Echo. It may save short sticky notes and read back only those.
How a request is refused is tested in echo-listener/test_notes.py and test_brain.py, and the locked-down Claude in test_claude_bridge.py. This file guards
the whole package: no part that is installed may know where a vault is, so a new skill cannot open one by accident."""
import ast, re, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "echo-listener"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import echo_brain
from test_setup import GOOD, Base

SKIP = {".git", "tests", "docs", "licenses", ".venv"}
# The files that recognise the word, in order to refuse it. A new one belongs here only after a person has read what it does.
KNOW_THE_WORD = {"echo-listener/echo_notes.py", "echo-listener/echo_actions.py", "echo-listener/echo_listener.py", "echo-listener/echo_local_tier.py", "echo-listener/echo_local_tier_prompts.py"}
WORD = re.compile(r"vault|obsidian", re.I)
PLACE = re.compile(r"[/~.\\](?:vaults?|obsidian)\b(?!\.\*)|\b(?:vaults?|obsidian)[/\\](?![bsdw])|[A-Z]+_(?:VAULT|OBSIDIAN)|(?:VAULT|OBSIDIAN)_[A-Z]+", re.I)


def shipped():
    for p in sorted(ROOT.rglob("*")):
        rel = p.relative_to(ROOT)
        if p.is_file() and rel.parts[0] not in SKIP and not p.name.startswith("test_") and p.suffix in (".py", ".sh", ".js", ".html", ".yaml", ".json", ".toml", ".conf", ".inc", ".acl", ".service", ".timer"):
            yield str(rel), p.read_text(errors="replace")


def places(source):
    """Strings in Python code that could name a vault's folder or a setting for one."""
    return [n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant) and isinstance(n.value, str) and PLACE.search(n.value)]


class VaultRule(Base):
    def test_only_the_refusing_files_know_the_word(self):
        self.assertEqual({name for name, text in shipped() if WORD.search(text)}, KNOW_THE_WORD)

    def test_none_of_them_names_a_place(self):
        for name, text in shipped():
            if name in KNOW_THE_WORD:
                self.assertEqual(places(text), [], name)

    def test_the_guard_would_notice_a_place(self):
        for code in ('open("/home/a/Vault/x.md")', 'P = os.path.expanduser("~/vault")', 'os.environ["ECHO_VAULT_DIR"]', 'root / "Vault/notes"', '"~/Documents/Obsidian"'):
            self.assertTrue(places(code), code)

    def test_nothing_that_is_installed_mentions_one(self):
        self.settings(GOOD.format(d=self.d) + '[claude]\nenabled = true\nprogram = "/bin/true"\n[local_model]\nenabled = true\nmodel = "m"\n')
        self.go("install")
        for name, (body, _mode) in self.tree().items():
            if not name.startswith("ha/www/"):
                self.assertNotRegex(body, rb"(?i)vault|obsidian", name)

    def test_the_note_tool_takes_words_and_never_a_place(self):
        note = echo_brain.NAMES["note"]["properties"]
        self.assertEqual(set(note), {"action", "text"})
        self.assertEqual(set(note["action"]["enum"]), {"add", "read", "find", "clear"})
        for tool, spec in echo_brain.NAMES.items():
            self.assertFalse({"path", "file", "folder", "directory"} & set(spec["properties"]), tool)


if __name__ == "__main__":
    unittest.main()
