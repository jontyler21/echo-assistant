#!/usr/bin/env python3
"""Tests for `echo_setup.py update` with two real releases in a git repository of their own. Services, containers and packages are stand-ins."""
import os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_setup import GOOD, ROOT, TOKEN

GIT = ["git", "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]


def git(folder, *args):
    return subprocess.run([*GIT, "-C", str(folder), *args], check=True, text=True, capture_output=True).stdout.strip()


class Release(unittest.TestCase):
    """v0.9.0 installed from a clone; v0.9.1 waits upstream with another page and another wake word patch."""

    @classmethod
    def setUpClass(cls):
        t = tempfile.TemporaryDirectory(); cls.addClassCleanup(t.cleanup)
        cls.up = up = Path(t.name) / "up"
        shutil.copytree(ROOT, up, ignore=shutil.ignore_patterns(".git", "__pycache__", ".fake", ".venv"))
        cls.change(up / "setup/echo_setup.py", "\n\ndef download(", "\n\nMODELS = []        # this test has no network\n\n\ndef download(")
        cls.change(up / "setup/echo_setup.py", "DOCTOR_S = 300", "DOCTOR_S = 0")
        (up / "VERSION").write_text("0.9.0\n")
        git(up.parent, "init", "-q", str(up))
        cls.release("0.9.0")
        for f in ("web/dashboard.html", "echo-ops/containers/wake-patch/handler.py"):
            with open(up / f, "a") as h:
                h.write("\n# new in 0.9.1\n" if f.endswith(".py") else "\n<!-- new in 0.9.1 -->\n")
        cls.release("0.9.1")

    @staticmethod
    def change(path, a, b):
        text = path.read_text()
        assert text.count(a) == 1, (path, a)
        path.write_text(text.replace(a, b))

    @classmethod
    def release(cls, version, tag=None):
        (cls.up / "VERSION").write_text(version + "\n")
        git(cls.up, "add", "-A"); git(cls.up, "commit", "-q", "--allow-empty", "-m", version); git(cls.up, "tag", tag or "v" + version)

    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        self.app = self.d / "app"
        git(self.d, "clone", "-q", "--depth", "1", "--branch", "v0.9.0", f"file://{self.up}", str(self.app))
        (self.d / "bin").mkdir(); (self.d / "home").mkdir()
        for name in ("systemctl", "docker"):
            self.fake(name, f'echo "{name} $@" >> "{self.d}/calls"')
        for name in ("adb", "ffmpeg", "bwrap"):
            self.fake(name, "exit 1")
        self.fake("uv", f'''echo "uv $@" >> "{self.d}/calls"
[ -e "{self.d}/uv-fails" ] && {{ echo "no network" >&2; exit 1; }}
if [ "$1" = venv ]; then for f; do :; done; mkdir -p "$f/bin"; printf '#!/bin/sh\\necho 3.14\\n' > "$f/bin/python"; chmod +x "$f/bin/python"; fi''')
        self.env = {**os.environ, "HOME": str(self.d / "home"), "PATH": f"{self.d}/bin:{os.environ['PATH']}", "ECHO_ASSISTANT_CONF": str(self.d / "conf"), "ECHO_ASSISTANT_UNITS": str(self.d / "units")}
        self.go("init")
        (self.d / "conf/settings.toml").write_text(GOOD.format(d=self.d))
        (self.d / "conf/secrets.env").write_text(f"HA_TOKEN={TOKEN}\n")

    def fake(self, name, body):
        p = self.d / "bin" / name
        p.write_text("#!/bin/sh\n" + body + "\n"); p.chmod(0o755)

    def go(self, *args, status=0):
        r = subprocess.run([sys.executable, str(self.app / "setup/echo_setup.py"), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env, timeout=120)
        self.assertEqual(r.returncode, status, r.stdout)
        self.assertNotIn(TOKEN, r.stdout); self.assertNotIn("Traceback", r.stdout)
        return r.stdout

    def installed(self):
        self.go("install"); (self.d / "calls").unlink()

    def version(self):
        return (self.app / "VERSION").read_text().strip()

    def page(self):
        return "new in 0.9.1" in (self.d / "ha/www/dashboard.html").read_text()

    def calls(self):
        return (self.d / "calls").read_text() if (self.d / "calls").exists() else ""


class Update(Release):
    def test_check_only_looks(self):
        self.installed()
        out = self.go("update", "--check")
        self.assertIn("0.9.0", out); self.assertIn("0.9.1", out); self.assertIn("releases/tag/v0.9.1", out)
        self.assertEqual((self.version(), self.page(), self.calls()), ("0.9.0", False, ""))

    def test_everything_is_brought_to_the_new_version_and_yours_stays(self):
        self.installed()
        mine = {p: (self.d / p).read_bytes() for p in ("conf/settings.toml", "conf/secrets.env", "conf/mqtt-echo.pass", "data/nginx/tls/cert.pem", "ha/configuration.yaml")}
        out = self.go("update", status=1)       # 1: the doctor has nothing real to talk to here
        self.assertIn("0.9.1 is installed", out)
        self.assertEqual((self.version(), self.page()), ("0.9.1", True))
        self.assertEqual({p: (self.d / p).read_bytes() for p in mine}, mine)
        calls = self.calls()
        order = [calls.index(x) for x in ("uv pip sync", "up -d", "restart openwakeword", "--user restart echo-listener.service")]
        self.assertEqual(order, sorted(order), calls)
        self.assertNotIn("microphone program", out)
        self.assertIn('yours is still "Hey Jarvis"', out, "the settings here are from before there was a choice")
        self.assertIn('ECHO_WAKE_NAMES="hey_jarvis"', (self.d / "conf/echo.env").read_text())
        self.assertIn("newest", self.go("update"))

    def test_an_update_that_broke_off_is_finished_by_the_same_command(self):
        self.installed()
        (self.d / "uv-fails").touch()
        out = self.go("update", status=2)
        self.assertIn("no network", out); self.assertIn("update --to v0.9.0", out)
        self.assertEqual((self.version(), self.page()), ("0.9.1", False))
        (self.d / "uv-fails").unlink()
        self.go("update", status=1)
        self.assertTrue(self.page()); self.assertIn("newest", self.go("update"))

    def test_an_update_that_broke_off_can_be_taken_back(self):
        self.installed()
        (self.d / "uv-fails").touch(); self.go("update", status=2); (self.d / "uv-fails").unlink()
        self.assertIn("v0.9.0 is installed", self.go("update", "--to", "v0.9.0", status=1))
        self.assertEqual((self.version(), self.page()), ("0.9.0", False))
        self.assertIn("v0.9.0 already", self.go("update", "--to", "v0.9.0"))

    def test_a_new_microphone_program_is_mentioned(self):
        self.installed()
        with open(self.up / "barge-in/spicap/spicap.c", "a") as f:
            f.write("/* new */\n")
        self.release("0.9.3")
        self.addCleanup(git, self.up, "reset", "-q", "--hard", "v0.9.1"); self.addCleanup(git, self.up, "tag", "-d", "v0.9.3")
        self.assertIn("microphone program", self.go("update", status=1))

    def test_a_folder_without_git_is_replaced_by_a_clone(self):
        self.installed()
        shutil.rmtree(self.app / ".git")
        self.app = self.d / "clone"
        git(self.d, "clone", "-q", "--branch", "v0.9.0", f"file://{self.up}", str(self.app))
        password = (self.d / "conf/mqtt-echo.pass").read_bytes()
        self.go("install", "--start")
        self.assertIn(f"{self.app}/echo-listener/echo_listener.py", (self.d / "units/echo-listener.service").read_text())
        self.assertEqual((self.d / "conf/mqtt-echo.pass").read_bytes(), password)
        self.go("update", status=1); self.assertTrue(self.page())

    def test_back_to_the_version_before(self):
        self.installed()
        self.go("update", status=1)
        self.assertIn("0.9.0 is installed", self.go("update", "--to", "v0.9.0", status=1))
        self.assertEqual((self.version(), self.page()), ("0.9.0", False))

    def test_before_the_first_install_only_the_files_change(self):
        out = self.go("update")
        self.assertIn("0.9.1", out); self.assertEqual(self.version(), "0.9.1"); self.assertNotIn("up -d", self.calls())


class Refused(Release):
    def refused(self, word, *args):
        before = (git(self.app, "rev-parse", "HEAD"), git(self.app, "status", "--porcelain"))
        self.assertIn(word, self.go("update", *args, status=2))
        self.assertEqual((git(self.app, "rev-parse", "HEAD"), git(self.app, "status", "--porcelain")), before)
        self.assertNotIn("up -d", self.calls())

    def test_a_folder_with_edited_files(self):
        self.installed()
        (self.app / "web/dashboard.html").write_text("edited")
        self.refused("web/dashboard.html")

    def test_wrong_settings(self):
        self.installed()
        (self.d / "conf/settings.toml").write_text(GOOD.format(d=self.d).replace("10.0.0.9", "nonsense"))
        self.refused("nothing was changed")

    def test_no_connection(self):
        self.installed()
        git(self.app, "remote", "set-url", "origin", f"file://{self.d}/gone")
        self.refused("nothing was changed")

    def test_a_version_that_does_not_exist(self):
        self.installed()
        self.refused("v0.8.0", "--to", "v0.8.0")

    def test_words_that_are_not_a_version(self):
        for bad in ("main", "0.9.1", "v1", "v0.9.1;x"):
            self.assertIn("must look like", self.go("update", "--to", bad, status=2))

    def test_a_folder_that_was_not_cloned(self):
        shutil.rmtree(self.app / ".git")
        self.assertIn("docs/install.md", self.go("update", status=2))
        git(self.d, "init", "-q", str(self.d))          # a repository of yours around it is not the project's
        self.assertIn("docs/install.md", self.go("update", status=2))

    def test_other_tags_are_not_releases(self):
        for tag in ("v0.10.0-rc1", "nightly"):
            git(self.up, "tag", tag); self.addCleanup(git, self.up, "tag", "-d", tag)
        self.assertNotIn("0.10.0", self.go("update", "--check"))

    def test_a_tag_whose_files_say_another_version(self):
        git(self.up, "tag", "v0.9.2"); self.addCleanup(git, self.up, "tag", "-d", "v0.9.2")
        self.installed()
        self.refused("v0.9.2")


class Numbers(unittest.TestCase):
    def test_versions_are_compared_as_numbers(self):
        sys.path.insert(0, str(ROOT / "setup"))
        import updates
        self.assertEqual(updates.newest_of(["v0.9.0", "v0.10.0", "v0.9.9", "v2", "x"]), "v0.10.0")
        self.assertIsNone(updates.newest_of([]))

    def test_the_version_is_the_same_everywhere(self):
        version = (ROOT / "VERSION").read_text().strip()
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        for f in ("README.md", "docs/install.md"):
            self.assertLessEqual(set(re.findall(r"--branch v(\S+)", (ROOT / f).read_text())), {version}, f)
        self.assertEqual(re.search(r"(?m)^## (\S+)", (ROOT / "CHANGELOG.md").read_text()).group(1), version)


if __name__ == "__main__":
    unittest.main()
