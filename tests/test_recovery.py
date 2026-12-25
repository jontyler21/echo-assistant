#!/usr/bin/env python3
"""What the installer does when something goes wrong: stopped halfway, no service manager, broken environments, a second copy running, damaged files."""
import fcntl, io, os, shutil, subprocess, sys, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_setup import GOOD, ROOT, Base

PHONE = '[phone_remote]\nenabled = true\npublic_origin = "https://pc.example.ts.net:8443"\nallowed_users = ["me@example.com"]\n'


class Interrupted(Base):
    def test_an_install_stopped_at_any_file_can_be_finished_or_undone(self):
        before = self.tree()
        self.go("install")
        whole = set(self.tree())
        self.go("uninstall")
        real, n = self.m.write, [0]

        def counts(*args):
            n[0] += 1
            real(*args)
        with mock.patch.object(self.m, "write", counts):
            self.go("install")
        self.go("uninstall")
        writes = n[0]
        self.assertGreater(writes, 100)
        for stop in range(1, writes + 1, 7):
            n = [0]

            def dies(*args):
                n[0] += 1
                if n[0] == stop:
                    raise KeyboardInterrupt
                real(*args)
            with self.subTest(stop=stop):
                with mock.patch.object(self.m, "write", dies), self.assertRaises(KeyboardInterrupt):
                    self.go("install")
                self.go("install")
                self.assertEqual(set(self.tree()), whole)
                self.go("uninstall")
                self.assertEqual({k: v for k, v in self.tree().items() if k in before}, before)

    def test_a_stopped_command_says_how_to_go_on(self):
        err = io.StringIO()
        with mock.patch.object(self.m, "main", side_effect=KeyboardInterrupt), redirect_stderr(err):
            self.assertEqual(self.m.guarded(), 130)
        self.assertIn("run the same command again", err.getvalue())

    def test_a_full_disk_is_one_line_and_not_a_traceback(self):
        err = io.StringIO()
        with mock.patch.object(self.m, "main", side_effect=OSError(28, "No space left on device", "/x")), redirect_stderr(err):
            self.assertEqual(self.m.guarded(), 2)
        self.assertEqual(err.getvalue(), "echo_setup: /x: No space left on device\n")

    def test_a_certificate_cut_off_halfway_is_made_again(self):
        self.go("install")
        cert, key = self.d / "data/nginx/tls/cert.pem", self.d / "data/nginx/tls/key.pem"
        good = cert.read_bytes()
        self.go("install")
        self.assertEqual(cert.read_bytes(), good)
        for broken in (cert, key):
            broken.write_bytes(b"")
            self.go("install")
            self.assertIn(b"BEGIN CERTIFICATE", cert.read_bytes())
            self.assertIn(b"PRIVATE KEY", key.read_bytes())

    def test_an_empty_password_file_is_made_again(self):
        self.go("install")
        for name in ("conf/mqtt-echo.pass", "data/mosquitto/config/passwd"):
            (self.d / name).write_bytes(b"")
            self.go("install")
            self.assertGreater(len((self.d / name).read_bytes()), 20)

    def test_a_damaged_list_of_files_can_be_replaced_as_the_message_says(self):
        self.go("install")
        note = self.d / "conf/installed.json"
        note.write_text("")
        msg = str(self.refused("install"))
        self.assertIn("install --replace", msg)
        note.unlink()
        self.go("install", "--replace")
        self.go("uninstall")
        self.assertEqual(list((self.d / "units").iterdir()), [])


class Services(Base):
    def test_without_a_service_manager_nothing_is_written(self):
        self.fake("systemctl", 'echo "Failed to connect to bus: No medium found" >&2; exit 1')
        before = self.tree()
        self.assertIn("log in", str(self.refused("install")))
        self.assertEqual(before, self.tree())
        self.assertIn("Dry run", self.go("install", "--dry-run"))

    def test_uninstall_without_a_service_manager_keeps_the_files(self):
        self.go("install")
        self.fake("systemctl", 'echo "Failed to connect to bus: No medium found" >&2; exit 1')
        before = self.tree()
        self.assertIn("nothing was changed", str(self.refused("uninstall")))
        self.assertEqual(before, self.tree())

    def test_uninstall_does_not_name_a_service_whose_file_is_gone(self):
        # systemctl disable stops nothing at all when one of the names does not exist
        self.go("install")
        (self.d / "units/echo-tts.service").unlink()
        (self.d / "calls").unlink()
        self.go("uninstall")
        line = next(l for l in (self.d / "calls").read_text().splitlines() if "disable" in l)
        self.assertNotIn("echo-tts.service", line)
        self.assertIn("echo-listener.service", line)

    def test_services_that_will_not_stop_keep_their_files(self):
        self.go("install")
        self.fake("systemctl", 'case "$*" in *disable*) echo "Job timed out" >&2; exit 1;; esac')
        before = self.tree()
        self.assertIn("Job timed out", str(self.refused("uninstall")))
        self.assertEqual(before, self.tree())

    def test_a_switched_off_part_gives_back_the_file_it_replaced(self):
        p = self.d / "units/echo-phone-remote.service"
        p.parent.mkdir()
        p.write_text("mine")
        self.settings(GOOD.format(d=self.d) + PHONE)
        self.go("install", "--replace")
        self.assertNotEqual(p.read_text(), "mine")
        self.settings(GOOD.format(d=self.d))
        self.go("install")
        self.assertEqual(p.read_text(), "mine")

    def test_a_program_that_hangs_or_is_missing_does_not_stop_the_doctor(self):
        self.assertEqual(self.m.run("no-such-program-here").returncode, 127)
        self.fake("slow", "exec sleep 20")
        self.assertEqual(self.m.run("slow", timeout=0.2).returncode, 124)


class OneAtATime(Base):
    def held(self):
        fd = os.open(self.d / "conf", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def test_a_second_install_is_refused(self):
        self.held()
        for cmd in ("install", "uninstall", "models", "venvs"):
            with self.subTest(cmd):
                self.assertIn("already running", str(self.refused(cmd)))

    def test_the_timer_waits_for_its_next_turn(self):
        self.held()
        self.assertIn("already running", self.go("find-echo"))

    def test_the_lock_is_free_again_afterwards(self):
        self.go("install")
        self.assertIn("already in place", self.go("install"))


class Environments(Base):
    def setUp(self):
        super().setUp()
        # a stand-in for uv that makes an environment the way uv does, and refuses one that exists
        self.fake("uv", f'''echo "$@" >> "{self.d}/uv-calls"
if [ "$1" = venv ]; then
  for last; do :; done
  [ -e "$last" ] && {{ echo "exists: $last" >&2; exit 2; }}
  mkdir -p "$last/bin"; printf '#!/bin/sh\\necho 3.14\\n' > "$last/bin/python"; chmod +x "$last/bin/python"
fi''')

    def made(self):
        f = self.d / "uv-calls"
        n = sum(l.startswith("venv") for l in f.read_text().splitlines()) if f.exists() else 0
        f.unlink(missing_ok=True)
        return n

    def test_good_environments_are_kept(self):
        self.go("venvs")
        self.assertEqual(self.made(), 2)
        self.go("venvs")
        self.assertEqual(self.made(), 0)

    def test_a_broken_one_is_made_again(self):
        self.go("venvs")
        self.made()
        python = self.d / "data/venvs/main/bin/python"
        for damage in (lambda: python.unlink(), lambda: python.write_text("#!/bin/sh\nexit 1\n"), lambda: python.write_text("#!/bin/sh\necho 3.13\n"),
                       lambda: (python.unlink(), python.symlink_to("/no/such/python"))):
            damage()
            self.go("venvs")
            self.assertEqual(self.made(), 1)
        self.assertEqual(self.m.run(python).stdout.strip(), "3.14")

    def test_one_whose_packages_were_not_finished_is_made_again(self):
        # uv takes a package that was half written when it was stopped for a complete one, so syncing again does not repair it
        uv = (self.d / "bin/uv").read_text()
        for stop in ('kill -INT "$PPID"; sleep 1', "exit 2", 'kill -KILL "$PPID"'):
            with self.subTest(stop):
                self.fake("uv", 'if [ "$1" = pip ]; then ' + stop + "; fi\n" + uv.split("\n", 1)[1])
                r = subprocess.run([sys.executable, ROOT / "setup/echo_setup.py", "venvs"], capture_output=True, text=True, env={**os.environ, "ECHO_ASSISTANT_CONF": str(self.m.CONF)})
                self.assertNotEqual(r.returncode, 0, r.stdout)
                (self.d / "bin/uv").write_text(uv)
                self.made()
                self.assertIn("making it again", self.go("venvs"))
                self.assertGreaterEqual(self.made(), 1)
                self.go("venvs")
                self.assertEqual(self.made(), 0)
                shutil.rmtree(self.d / "data/venvs")

    def test_a_link_in_its_place_is_not_followed_and_not_removed(self):
        other = self.d / "precious"
        other.mkdir()
        (other / "file").write_text("keep")
        (self.d / "data/venvs").mkdir(parents=True)
        (self.d / "data/venvs/main").symlink_to(other)
        self.assertIn("is a link", str(self.refused("venvs")))
        self.assertEqual((other / "file").read_text(), "keep")

    def test_wrong_folder_in_the_settings_is_named(self):
        self.settings(GOOD.format(d=self.d).replace(f'"{self.d}/data"', "5"))
        for cmd in ("venvs", "models"):
            self.assertIn("[host] data_dir", str(self.refused(cmd)))


if __name__ == "__main__":
    unittest.main()
