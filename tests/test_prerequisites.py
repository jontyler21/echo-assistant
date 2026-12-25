#!/usr/bin/env python3
"""Tests for setup/prerequisites.py: which Linux this is, and that the advice fits it. Nothing is installed."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import prerequisites as p


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        e = mock.patch.dict(os.environ, {"PATH": str(self.d)}); e.start(); self.addCleanup(e.stop)

    def fake(self, name, body="exit 0"):
        (self.d / name).write_text("#!/bin/sh\n" + body + "\n"); (self.d / name).chmod(0o755)

    def on(self, distro):
        m = mock.patch.object(p, "distribution", return_value=distro); m.start(); self.addCleanup(m.stop)


class Distribution(Case):
    def test_known_systems_and_those_made_from_them(self):
        for text, want in (('ID=ubuntu\nID_LIKE=debian\n', "ubuntu"), ('PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\n', "debian"), ('ID=arch\n', "arch"),
                           ('ID=linuxmint\nID_LIKE="ubuntu debian"\n', "ubuntu"), ('ID="endeavouros"\nID_LIKE="arch"\n', "arch"), ('ID=fedora\n', None), ('', None), ('nonsense\n=\n', None)):
            (self.d / "r").write_text(text)
            self.assertEqual(p.distribution(self.d / "r"), want, text)
        self.assertIsNone(p.distribution(self.d / "none"))


class Programs(Case):
    def test_nothing_missing_says_nothing(self):
        for n in ("adb", "docker", "openssl", "ffmpeg", "bwrap", "uv", "systemctl", "systemd-run"):
            self.fake(n)
        self.on("debian")
        self.assertEqual(p.missing_programs() + p.missing_uv() + p.docker_problems(), [])

    def test_the_command_names_only_what_is_missing(self):
        self.fake("openssl"); self.fake("ffmpeg"); self.fake("adb")
        for distro, want in (("ubuntu", "sudo apt install docker.io bubblewrap"), ("debian", "sudo apt install docker.io docker-cli bubblewrap"), ("arch", "sudo pacman -S --needed docker bubblewrap")):
            with self.subTest(distro):
                self.on(distro); (line,) = p.missing_programs()
                self.assertTrue(line.startswith("missing: docker, bwrap;")); self.assertTrue(line.endswith(want), line)

    def test_another_linux_gets_names_but_no_command(self):
        self.on(None); (line,) = p.missing_programs()
        self.assertNotIn("sudo", line); self.assertIn("bubblewrap", line)

    def test_uv(self):
        for distro, want in (("ubuntu", "sudo apt install pipx and then: pipx install uv"), ("arch", "sudo pacman -S --needed uv")):
            self.on(distro); self.assertIn(want, p.missing_uv()[0])
        self.fake("pipx"); self.on("debian"); self.assertNotIn("sudo", p.missing_uv()[0]); self.assertIn("pipx ensurepath", p.missing_uv()[0])

    def test_docker_without_compose_permission_or_daemon(self):
        self.fake("docker", '[ "$1" = compose ] && exit 1; echo "permission denied while trying to connect" >&2; exit 1')
        self.on("ubuntu"); a, b = p.docker_problems()
        self.assertIn("docker-compose-v2", a); self.assertIn('usermod -aG docker "$USER"', b); self.assertIn("restart the computer", b)
        self.on("debian"); self.assertTrue(p.docker_problems()[0].endswith("sudo apt install docker-compose (Debian 13 or newer)"))
        self.fake("docker", '[ "$1" = compose ] && exit 0; echo "Cannot connect to the Docker daemon" >&2; exit 1')
        (a,) = p.docker_problems(); self.assertIn("systemctl enable --now docker", a)

    def test_services_that_do_not_have_the_group_yet(self):
        self.fake("docker"); self.fake("systemctl", "echo running"); self.fake("systemd-run", "exit 1")
        (a,) = p.docker_problems(); self.assertIn("background services may not yet", a)

    def test_a_docker_somewhere_else_gets_no_advice_about_the_system_one(self):
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///run/user/1000/docker.sock"}):
            self.fake("docker"); self.fake("systemctl", "echo running"); self.fake("systemd-run", "exit 1")
            self.assertEqual(p.docker_problems(), [])
            self.fake("docker", '[ "$1" = compose ]'); (a,) = p.docker_problems(); self.assertNotIn("sudo", a)

    def test_the_vulkan_library_is_asked_for_only_with_a_card_that_uses_it(self):
        def card(name, cls, vendor):
            (self.d / "pci" / name).mkdir(parents=True); (self.d / "pci" / name / "class").write_text(cls + "\n"); (self.d / "pci" / name / "vendor").write_text(vendor + "\n")
        self.on("debian")
        gone, there = mock.patch.object(p.ctypes, "CDLL", side_effect=OSError), mock.patch.object(p.ctypes, "CDLL")
        card("0", "0x030000", "0x8086"); card("1", "0x020000", "0x10de")
        with gone:
            self.assertEqual(p.vulkan_problem(self.d / "pci"), "")
            card("2", "0x030000", "0x10de")
            self.assertTrue(p.vulkan_problem(self.d / "pci").endswith("sudo apt install libvulkan1"))
        with there:
            self.assertEqual(p.vulkan_problem(self.d / "pci"), "")

    def test_no_advice_runs_anything_as_root(self):
        ran = []
        with mock.patch.object(p.subprocess, "run", side_effect=lambda c, **k: ran.append(c) or subprocess.CompletedProcess(c, 1, "", "")):
            self.fake("docker"); self.on("ubuntu"); p.missing_programs(); p.missing_uv(); p.docker_problems()
        self.assertTrue(ran); self.assertFalse([c for c in ran if "sudo" in c or c[0] not in ("docker", "systemctl", "systemd-run")])


if __name__ == "__main__":
    unittest.main()
