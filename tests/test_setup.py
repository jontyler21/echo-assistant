#!/usr/bin/env python3
"""Tests for setup/echo_setup.py in a temporary home: settings checks, install, repeat, change, undo, moved Echo, downloads."""
import base64, functools, hashlib, http.server, importlib.util, io, json, os, re, shlex, stat, subprocess, sys, tempfile, threading, unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "test-token-0123456789-abcdefghij"
GOOD = """
[host]
lan_ip = "10.0.0.5"
timezone = "Europe/Berlin"
data_dir = "{d}/data"
[echo]
ip = "10.0.0.9"
mac = "AA:bb:cc:dd:ee:01"
[home_assistant]
config_dir = "{d}/ha"
climate = [{{ entity = "climate.hall", label = "Hall" }}]
"""


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        env = {"ECHO_ASSISTANT_CONF": str(self.d / "conf"), "ECHO_ASSISTANT_UNITS": str(self.d / "units"), "PATH": f"{self.d}/bin:" + os.environ["PATH"]}
        p = mock.patch.dict(os.environ, env)
        p.start(); self.addCleanup(p.stop)
        (self.d / "bin").mkdir()
        self.fake("systemctl", 'echo "$@" >> "%s/calls"' % self.d)
        for n in ("adb", "uv", "ffmpeg", "bwrap"):
            self.fake(n, "exit 1")
        self.fake("docker", 'case "$1" in compose|info) exit 0;; esac; exit 1')
        spec = importlib.util.spec_from_file_location("echo_setup", ROOT / "setup" / "echo_setup.py")
        self.m = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.m)
        self.go("init")
        self.settings(GOOD.format(d=self.d))
        (self.d / "conf/secrets.env").write_text(f"HA_TOKEN={TOKEN}\n")

    def fake(self, name, body):
        p = self.d / "bin" / name
        p.write_text("#!/bin/sh\n" + body + "\n"); p.chmod(0o755)

    def settings(self, text):
        (self.d / "conf/settings.toml").write_text(text)

    def go(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["echo_setup.py", *args]), redirect_stdout(out):
            self.m.main()
        self.assertNotIn(TOKEN, out.getvalue())
        return out.getvalue()

    def refused(self, *args):
        with self.assertRaises(self.m.Problem) as c:
            self.go(*args)
        return c.exception

    def tree(self):
        return {str(p.relative_to(self.d)): (p.read_bytes(), p.stat().st_mode) for p in self.d.rglob("*") if p.is_file() and p.name != "calls"}


class Settings(Base):
    def test_example_has_every_setting_and_only_them(self):
        import tomllib
        ex = tomllib.loads((ROOT / "config/settings.example.toml").read_text())
        self.assertEqual({s: set(v) for s, v in ex.items()}, {s: set(v) for s, v in self.m.SCHEMA.items()})

    def test_empty_example_says_what_is_needed(self):
        self.settings((ROOT / "config/settings.example.toml").read_text())
        bad = " ".join(self.m.load()[1])
        self.assertIn("[host] lan_ip is empty", bad); self.assertIn("[echo] ip is empty", bad)

    def test_wrong_values_are_named(self):
        for line, sec, word in (('lan_ip = "8.8.8.8"', "host", "own network"), ('lan_ip = 5', "host", "address"), ('timezone = "Europe/Berln"', "host", "not a time zone"), ('ip = "10.0.0.9; reboot"', "echo", "address"), ('volume_cap = 99', "echo", "1 to 15"),
                                ('volume_cap = true', "echo", "whole number"), ('auto_dim = "yes"', "echo", "true or false"), ('weather_entity = "home"', "home_assistant", "entity"), ('colour = 1', "echo", "not a known setting"),
                                ('spoken_ack = "a\\"b"', "assistant", "without quotes"), ('spoken_ack = "$(id)"', "assistant", "without quotes"), ('spoken_ack = "a\\nb"', "assistant", "without quotes"),
                                ('enabled = true', "tv", "needed when enabled"), ('data_dir = "/a b"', "host", "without spaces"), ('allowed_users = ["me"]', "phone_remote", "logins")):
            base = GOOD.format(d=self.d)
            key = line.split(" =")[0]
            body = base.replace(f"[{sec}]\n", "") if f"[{sec}]" not in base else base
            if f"[{sec}]" in base:
                head, tail = base.split(f"[{sec}]\n", 1)
                block, sep, rest = tail.partition("\n[")
                block = "\n".join(x for x in block.split("\n") if not x.startswith(key + " ="))
                body = head + f"[{sec}]\n{line}\n" + block + sep + rest
            else:
                body = base + f"[{sec}]\n{line}\n"
            self.settings(body)
            bad = self.m.load()[1]
            self.assertTrue(any(f"[{sec}] {key}" in b or "needed when" in b for b in bad) and any(word in b for b in bad), (line, bad))

    def test_broken_file_and_missing_file(self):
        self.settings("[host\n")
        with self.assertRaisesRegex(self.m.Problem, "cannot be read"): self.m.load()
        (self.d / "conf/settings.toml").unlink()
        with self.assertRaisesRegex(self.m.Problem, "init"): self.m.load()

    def test_token_file_open_to_others_is_refused(self):
        (self.d / "conf/secrets.env").chmod(0o644)
        bad = []; self.assertEqual(self.m.secret_token(bad), ""); self.assertIn("chmod 600", bad[0])

    def test_init_fills_in_this_computers_time_zone(self):
        (self.d / "conf/settings.toml").unlink()
        with mock.patch.object(self.m.os.path, "realpath", return_value="/usr/share/zoneinfo/Asia/Tokyo"):
            self.go("init")
        self.assertIn('timezone = "Asia/Tokyo" ', (self.d / "conf/settings.toml").read_text())

    def test_init_keeps_your_files(self):
        before = self.tree(); self.go("init"); self.assertEqual(before, self.tree())


class Install(Base):
    def test_dry_run_and_bad_settings_change_nothing(self):
        before = self.tree()
        self.assertIn("Dry run", self.go("install", "--dry-run"))
        self.settings(GOOD.format(d=self.d).replace("10.0.0.9", "nonsense")); before = self.tree()
        with self.assertRaisesRegex(self.m.Problem, "nothing was changed"): self.go("install")
        self.assertEqual(before, self.tree())

    def test_install_twice_then_uninstall(self):
        before = self.tree()
        self.go("install")
        first = self.tree()
        self.assertIn("already in place", self.go("install"))
        self.assertEqual(first, self.tree())
        for name, (body, mode) in first.items():        # no template marker left, and secrets closed to others
            if not name.startswith("ha/www") and not name.startswith("conf/s"):
                self.assertNotRegex(body, rb"@[A-Z][A-Z_]{2,}@", name)
            if TOKEN.encode() in body or name.endswith(("key.pem", "passwd", ".pass", "acl")):
                self.assertEqual(stat.S_IMODE(mode), 0o600, name)
        self.go("uninstall")
        left = set(self.tree()) - set(before)
        self.assertFalse([p for p in left if p.startswith(("units/", "ha/www", "ha/packages", "data/nginx/conf.d"))], left)
        self.assertEqual({k: v for k, v in self.tree().items() if k in before}, before)

    def test_a_file_of_yours_is_not_overwritten(self):
        p = self.d / "ha/www/dashboard.html"; p.parent.mkdir(parents=True); p.write_text("mine")
        before = self.tree()
        with self.assertRaisesRegex(self.m.Problem, "dashboard.html"): self.go("install")
        self.assertEqual(before, self.tree())
        self.go("install", "--replace")
        self.assertEqual((p.parent / "dashboard.html.before-echo-assistant").read_text(), "mine")
        self.go("uninstall"); self.assertEqual(p.read_text(), "mine")

    def test_a_second_replace_keeps_the_original_copy(self):
        p = self.d / "ha/www/dashboard.html"; p.parent.mkdir(parents=True); p.write_text("ORIGINAL")
        self.go("install", "--replace"); p.write_text("edited later"); self.go("install", "--replace")
        self.assertEqual((p.parent / "dashboard.html.before-echo-assistant").read_text(), "ORIGINAL")
        self.assertEqual((p.parent / "dashboard.html.before-echo-assistant-2").read_text(), "edited later")
        self.go("uninstall"); self.assertEqual(p.read_text(), "ORIGINAL")

    def test_a_folder_with_a_space_is_refused(self):
        with mock.patch.object(self.m, "ROOT", ROOT / "a b"), mock.patch.object(self.m, "open", lambda p, *a: open(str(p).replace("a b/", ""), *a), create=True):
            self.assertTrue(any("this folder" in b for b in self.m.load()[1]))

    def test_off_means_off(self):
        env = self.m.environment(self.m.load()[0])
        self.assertEqual((env["BRIDGE_SESSIONS"], env["BRIDGE_CLAUDE"], env["ECHO_HEARD_LOG"]), ("off", "off", ""))

    def test_the_wake_word(self):
        def env(extra):
            self.settings(GOOD.format(d=self.d) + "[assistant]\n" + extra)
            cfg, bad = self.m.load()
            self.assertEqual(bad, [])
            e = self.m.environment(cfg)
            return e["ECHO_WAKE_NAMES"], e["ECHO_WAKE_MODEL"]
        self.assertEqual(env(""), ("hey_jarvis", "builtin"), "settings from before there was a choice")
        self.assertEqual(env('wake_word = "hey jarvis"'), ("hey_jarvis", "builtin"))
        self.assertEqual(env('wake_model = "own"'), ("hey_jarvis", "own"))
        self.assertEqual(env('wake_word = "okay nocti"'), ("okay_nocti", "own"), "the image has no model for it")
        self.assertEqual(env('wake_word = "nocti"'), ("nocti", "own"))
        for wrong in ('"nokti"', '["nocti"]', "3"):
            self.settings(GOOD.format(d=self.d) + f"[assistant]\nwake_word = {wrong}\n")
            self.assertEqual([b for b in self.m.load()[1] if "wake_word must be one of" in b][1:], [], wrong)
            self.assertTrue(any("wake_word must be one of" in b for b in self.m.load()[1]), wrong)

    def test_a_new_installation_answers_to_nocti(self):
        (self.d / "conf/settings.toml").unlink()
        self.go("init")
        e = self.m.environment(self.m.load()[0] | {"host": {"lan_ip": "10.0.0.5", "timezone": "UTC", "data_dir": str(self.d)}})
        self.assertEqual((e["ECHO_WAKE_NAMES"], e["ECHO_WAKE_MODEL"]), ("nocti", "own"))

    def test_who_never_chose_a_wake_word_is_told(self):
        out = self.go("install")
        self.assertIn('yours is still "Hey Jarvis"', out); self.assertIn('wake_word = "nocti"', out); self.assertIn("up -d", out.split("wake word:")[1])
        self.assertIn('ECHO_WAKE_NAMES="hey_jarvis"', (self.d / "conf/echo.env").read_text())
        for word, model in (("hey jarvis", "hey_jarvis"), ("nocti", "nocti")):
            self.settings(GOOD.format(d=self.d) + f'[assistant]\nwake_word = "{word}"\n')
            self.assertNotIn("Hey Jarvis", self.go("install"))
            self.assertIn(f'ECHO_WAKE_NAMES="{model}"', (self.d / "conf/echo.env").read_text())

    def test_starting_often_is_not_taken_for_failing(self):
        self.go("install", "--start")
        calls = (self.d / "calls").read_text().splitlines()
        reset, restart = (next(i for i, c in enumerate(calls) if c.startswith(f"--user {what} ")) for what in ("reset-failed", "restart"))
        self.assertLess(reset, restart); self.assertIn("echo-listener.service", calls[reset])

    def test_edited_file_survives_uninstall(self):
        self.go("install"); p = self.d / "units/echo-tts.service"; p.write_text("edited")
        self.go("uninstall"); self.assertEqual(p.read_text(), "edited")

    def test_switching_a_part_off_removes_its_service(self):
        on = GOOD.format(d=self.d) + '[phone_remote]\nenabled = true\npublic_origin = "https://pc.example.ts.net:8443"\nallowed_users = ["me@example.com"]\n'
        self.settings(on); self.go("install"); self.assertTrue((self.d / "units/echo-phone-remote.service").exists())
        self.settings(GOOD.format(d=self.d)); self.go("install"); self.assertFalse((self.d / "units/echo-phone-remote.service").exists())
        self.assertIn("disable --now echo-phone-remote.service", (self.d / "calls").read_text())

    def test_environment_reads_the_same_in_bash(self):
        self.go("install")
        f = self.d / "conf/echo.env"
        want = {k: v[1:-1] for k, v in (l.split("=", 1) for l in f.read_text().splitlines() if not l.startswith("#"))}
        out = subprocess.run(["bash", "-c", f"set -a; . {shlex.quote(str(f))}; env -0"], capture_output=True, text=True).stdout
        got = dict(x.split("=", 1) for x in out.split("\0") if "=" in x)
        self.assertEqual({k: got.get(k) for k in want}, want)
        self.assertEqual(want["ECHO_TZ"], "Europe/Berlin")

    def test_every_variable_is_read_somewhere(self):
        code = "\n".join(p.read_text(errors="replace") for p in ROOT.rglob("*") if p.suffix in (".py", ".sh", ".yaml", ".acl", ".conf", ".inc") and not p.name.startswith("test_") and p.name != "echo_setup.py")
        names = self.m.environment(self.m.load()[0])
        self.assertEqual([n for n in names if not re.search(rf"\b{n}\b", code)], [])

    def test_home_assistant_files(self):
        import yaml
        self.go("install")
        cfg = (self.d / "ha/configuration.yaml").read_text(); self.assertIn("packages", cfg)
        text = (self.d / "ha/packages/echo_assistant.yaml").read_text()
        y = yaml.safe_load(text); self.assertNotIn("script", y); self.assertNotIn("claude", text.split("automation:")[1])
        self.assertIn("10.0.0.5:8123/local/dashboard.html", y["shell_command"]["echo_open_home"])
        self.settings(GOOD.format(d=self.d).replace("[home_assistant]", '[home_assistant]\nlight_entity = "light.lamp"') + "[claude]\nenabled = true\nprogram = \"/bin/true\"\n")
        self.go("install"); y = yaml.safe_load((self.d / "ha/packages/echo_assistant.yaml").read_text())
        self.assertEqual(set(y["script"]), {"good_night", "movie_mode", "bright_lights"})

    def test_mqtt_password_line(self):
        self.go("install")
        pw = (self.d / "conf/mqtt-echo.pass").read_text().strip()
        user, rest = (self.d / "data/mosquitto/config/passwd").read_text().strip().split(":", 1)
        _, kind, rounds, salt, key = rest.split("$")
        self.assertEqual((user, kind), ("echoshow", "7"))
        self.assertEqual(hashlib.pbkdf2_hmac("sha512", pw.encode(), base64.b64decode(salt), int(rounds), 64), base64.b64decode(key))

    def test_only_this_computer_and_the_echo_reach_the_pages(self):
        self.go("install")
        lines = [l for l in (self.d / "data/nginx/tls/lan-allow.inc").read_text().splitlines() if not l.startswith("#")]
        self.assertEqual(lines, ["allow 127.0.0.1;", "allow 10.0.0.5;", "allow 10.0.0.9;", "deny all;"])

    def test_the_echo_moved(self):
        self.go("install")
        self.fake("ip", "echo '10.0.0.77 dev lan0 lladdr aa:bb:cc:dd:ee:01 REACHABLE'")
        self.fake("adb", '[ "$2" = 10.0.0.77:5555 ] && echo device; exit 0')
        with mock.patch.object(self.m.time, "sleep"):
            self.go("find-echo")
        self.assertIn('ECHO_IP="10.0.0.77"', (self.d / "conf/echo.env").read_text())
        self.assertIn('ip = "10.0.0.9"', (self.d / "conf/settings.toml").read_text())      # your file is not edited
        (self.d / "conf/echo.env").write_text((self.d / "conf/echo.env").read_text().replace("10.0.0.77", "10.0.0.9"))
        self.assertIn("nothing was changed", str(self.refused("find-echo")))                # an edited file stops it, and it does not pretend to be done
        (self.d / "conf/echo.env").unlink(); self.go("install"); self.go("find-echo")
        self.assertIn('ECHO_IP="10.0.0.77"', (self.d / "conf/echo.env").read_text())
        self.settings(GOOD.format(d=self.d).replace("10.0.0.9", "10.0.0.8"))                # a new address in the settings wins
        self.assertEqual(self.m.load()[0]["echo"]["ip"], "10.0.0.8")

    def test_doctor_reports_failures_and_no_token(self):
        self.go("install"); out = io.StringIO()
        with mock.patch.object(sys, "argv", ["x", "doctor"]), redirect_stdout(out), self.assertRaises(SystemExit):
            self.m.main()
        self.assertRegex(out.getvalue(), r"(?m)^  FAIL  the Echo is connected at 10\.0\.0\.9"); self.assertNotIn(TOKEN, out.getvalue())


class Downloads(Base):
    def test_a_wrong_checksum_is_not_kept(self):
        dest = self.d / "x.bin"
        reply = mock.MagicMock(); reply.__enter__.return_value = reply; reply.url = "https://example.com/x"
        for body, ok in ((b"good", True), (b"evil", False)):
            reply.read.side_effect = io.BytesIO(body).read
            with mock.patch.object(self.m.urllib.request, "urlopen", return_value=reply), redirect_stdout(io.StringIO()):
                if ok:
                    self.m.download("https://example.com/x", dest, hashlib.sha256(b"good").hexdigest(), 4); dest.unlink()
                else:
                    with self.assertRaisesRegex(self.m.Problem, "checksum"): self.m.download("https://example.com/x", dest, hashlib.sha256(b"good").hexdigest(), 4)
        self.assertEqual([p for p in self.d.glob("x.bin*")], [])

    def test_every_model_is_pinned(self):
        for *_x, want, size, url in self.m.MODELS:
            self.assertRegex(want, r"^[0-9a-f]{64}$"); self.assertTrue(url.startswith("https://"))


if __name__ == "__main__":
    unittest.main()
