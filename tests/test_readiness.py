#!/usr/bin/env python3
"""Tests for setup/readiness.py: is this computer ready? Real sockets, stand-ins for docker, systemctl and ip."""
import io, os, re, socket, sys, tempfile, unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
sys.path.insert(0, str(ROOT / "tests"))
import readiness as R
from test_setup import Base


class Ready(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.bin = Path(t.name)
        p = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)
        self.fake("docker", "exit 1")
        self.fake("systemctl", "exit 3")

    def fake(self, name, body):
        p = self.bin / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)

    def listen(self):
        s = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(s.close)
        return s.getsockname()[1]

    def test_a_port_that_something_else_uses_is_named_with_its_purpose(self):
        port = self.listen()
        got = R.busy_ports([("voice", "127.0.0.1", port, "echo-tts.service")])
        self.assertEqual(len(got), 1)
        self.assertIn(str(port), got[0])
        self.assertIn("voice", got[0])

    def test_a_free_port_is_fine(self):
        s = socket.create_server(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertEqual(R.busy_ports([("voice", "127.0.0.1", port, "echo-tts.service")]), [])

    def test_our_own_running_parts_are_not_in_the_way(self):
        port = self.listen()
        self.fake("systemctl", '[ "$4" = echo-tts.service ]')
        self.assertEqual(R.busy_ports([("voice", "127.0.0.1", port, "echo-tts.service")]), [])
        self.fake("docker", "echo nginx; echo whisper")
        self.assertEqual(R.busy_ports([("pages", "127.0.0.1", port, "nginx")]), [])
        self.assertEqual(len(R.busy_ports([("wake word", "127.0.0.1", port, "openwakeword")])), 1)

    def test_an_address_of_another_computer(self):
        self.fake("ip", "echo '2: lan0    inet 10.0.0.5/24 brd 10.0.0.255 scope global lan0'")
        self.assertIsNone(R.address_problem("10.0.0.5"))
        why = R.address_problem("10.0.0.50")
        self.assertIn("10.0.0.50", why)
        self.assertIn("10.0.0.5", why.replace("10.0.0.50", ""))

    def test_no_answer_about_addresses_is_not_a_problem(self):
        self.fake("ip", "exit 1")
        self.assertIsNone(R.address_problem("10.0.0.50"))

    def test_disk_space(self):
        self.assertIsNone(R.space_problem(self.bin / "not/there/yet", 1))
        self.assertIn("free", R.space_problem(self.bin / "not/there/yet", 1 << 60))

    def test_processor(self):
        self.assertIsNone(R.processor_problem("x86_64"))
        self.assertIn("aarch64", R.processor_problem("aarch64"))


class Ports(Base):
    def test_the_list_has_every_port_that_the_containers_and_services_open(self):
        listed = {p for _n, _h, p, _o in R.ports("10.0.0.5", home_assistant=True, phone=True, camera=True)}
        text = (ROOT / "setup/templates/compose.yaml").read_text() + (ROOT / "setup/templates/nginx.conf").read_text()
        text += "".join(p.read_text() for p in (ROOT / "setup/templates/units").iterdir())
        opened = {int(x) for x in re.findall(r"127\.0\.0\.1:(\d+)(?::\d+\"|[),/ ]| and)", text)} | {int(x) for x in re.findall(r"}:(\d+):\d+", text)} | {int(x) for x in re.findall(r"listen\s+(?:[\d.]+:)?(\d+)", text)}
        opened |= {int(x) for x in re.findall(r"127\.0\.0\.1:\d+ and (\d+)", text)}
        self.assertLessEqual(opened, listed | {8123}, "a new port is missing in readiness.ports")
        self.assertTrue({1883, 1884, 8443, 10300, 10400, 5100, 10201} <= opened, opened)

    def test_the_local_model_has_a_port_only_when_the_package_runs_it(self):
        def mine(**more):
            return [p for _n, h, p, o in R.ports("10.0.0.5", False, False, False, **more) if (h, o) == ("127.0.0.1", "echo-model.service")]
        self.assertEqual((mine(), mine(model=8081)), ([], [8081]))

    def test_check_names_the_problems_and_install_only_warns(self):
        self.fake("ip", "echo '2: lan0    inet 10.0.0.7/24 scope global lan0'")
        err = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(err):
            self.go("check")
        self.assertIn("this computer has 10.0.0.7", err.getvalue())
        self.assertIn("warning: [host] lan_ip", self.go("install"))


if __name__ == "__main__":
    unittest.main()
