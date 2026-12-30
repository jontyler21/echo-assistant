#!/usr/bin/env python3
"""The steps of docs/install.md, done by a program, on the clean computer that run.sh makes. Every step says what it checks and stops at the first
surprise. Standard library only; the installer's own commands are used exactly as a person would type them."""
import array, json, os, re, shlex, signal, socket, struct, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT.parent
HOME, SIM = Path.home(), WORK / "sim"
CONF, DATA, UNITS = HOME / ".config/echo-assistant", HOME / ".local/share/echo-assistant", HOME / ".config/systemd/user"
LAN, HOST, ECHO = "10.213.77", "10.213.77.1", "10.213.77.9"
HA = f"http://{HOST}:8123"
SETUP = ["python3", str(ROOT / "setup/echo_setup.py")]


WAKE = {"nocti": "Okay Nocti.", "hey_jarvis": "Hey Jarvis."}

GUEST = ["docker", "exec", "echo-test-guest"]


def step(text):
    print(f"\n== {text}", flush=True)


def need(ok, what):
    print(f"  {'ok    ' if ok else 'FAILED'} {what}", flush=True)
    if not ok:
        raise SystemExit(1)


def sh(*cmd, status=0, timeout=900, **kw):
    r = subprocess.run([str(c) for c in cmd], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, **kw)
    if status is not None and r.returncode != status:
        print(r.stdout)
        need(False, f"{' '.join(map(str, cmd))[:200]} ended with {r.returncode}, not {status}")
    return r.stdout


def setup(*args, status=0):
    out = sh(*SETUP, *args, status=status)
    need("Traceback" not in out, f"echo_setup.py {' '.join(args)}")
    return out


def reaches(who, host, port):
    code = "import socket, sys\ntry: socket.create_connection((sys.argv[1], int(sys.argv[2])), 3); print('open')\nexcept OSError: print('closed')"
    return sh(*who, "python3", "-c", code, host, port).strip() == "open"


def until(what, seconds, f):
    end, start = time.monotonic() + seconds, time.monotonic()
    while True:
        try:
            got = f()
        except (OSError, ValueError, KeyError):
            got = None
        if got:
            print(f"  ok     {what} ({time.monotonic() - start:.0f} s)", flush=True)
            return got
        if time.monotonic() > end:
            need(False, f"{what} (waited {seconds} s)")
        time.sleep(1)


def interrupted(command, begins, seconds):
    """Start a command, press Ctrl-C some seconds after it prints a line that begins with this, and expect a readable end."""
    p = subprocess.Popen([*SETUP, command], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    out = ""
    for line in p.stdout:
        out += line
        if line.startswith(begins):
            time.sleep(seconds)
            os.killpg(p.pid, signal.SIGINT)
            break
    out += p.stdout.read()
    p.wait(60)
    if p.returncode == 0:
        print(f"  (skipped: {command} was done before it could be stopped)")
        return
    if "Traceback" in out or "stopped" not in out:
        print(out)
        need(False, f"{command}, stopped halfway, says so")
    need(True, f"{command}, stopped halfway, says so")


# ------------------------------------------------------------------ Home Assistant, as its own first pages do it
def ask(path, body=None, token=None, form=None):
    data = urllib.parse.urlencode(form).encode() if form else json.dumps(body).encode() if body is not None else None
    head = {"Content-Type": "application/x-www-form-urlencoded" if form else "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(urllib.request.Request(HA + path, data, head), timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise OSError(f"{path}: {e.code} {e.read()[:500]!r}") from None


class WebSocket:
    """One long-lived token can only be made over Home Assistant's websocket."""

    def __init__(self, token):
        self.s = socket.create_connection((HOST, 8123), 30)
        self.s.sendall(f"GET /api/websocket HTTP/1.1\r\nHost: {HOST}:8123\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        self.f = self.s.makefile("rb")
        while self.f.readline().strip():
            pass
        self.read()
        self.send({"type": "auth", "access_token": token})
        need(self.read()["type"] == "auth_ok", "Home Assistant accepts the new account")

    def send(self, message):
        data, mask = json.dumps(message).encode(), os.urandom(4)
        size = bytes([0x80 | len(data)]) if len(data) < 126 else b"\xfe" + struct.pack(">H", len(data))
        self.s.sendall(b"\x81" + size + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def read(self):
        n = self.f.read(2)[1]
        n = struct.unpack(">H", self.f.read(2))[0] if n == 126 else struct.unpack(">Q", self.f.read(8))[0] if n == 127 else n
        return json.loads(self.f.read(n))


def home_assistant():
    until("Home Assistant answers", 240, lambda: isinstance(ask("/api/onboarding"), list))
    me = {"client_id": HA + "/", "name": "Tester", "username": "tester", "password": os.urandom(12).hex(), "language": "en"}
    code = ask("/api/onboarding/users", me)["auth_code"]
    token = ask("/auth/token", form={"grant_type": "authorization_code", "code": code, "client_id": HA + "/"})["access_token"]
    for page in ("core_config", "analytics"):
        ask(f"/api/onboarding/{page}", {}, token)
    ask("/api/onboarding/integration", {"client_id": HA + "/", "redirect_uri": HA + "/"}, token)
    flow = ask("/api/config/config_entries/flow", {"handler": "mqtt"}, token)
    if flow["type"] == "menu":
        flow = ask(f"/api/config/config_entries/flow/{flow['flow_id']}", {"next_step_id": "broker"}, token)
    done = ask(f"/api/config/config_entries/flow/{flow['flow_id']}", {"broker": "127.0.0.1", "port": 1883, "other_settings": {"set_client_cert": False, "set_ca_cert": "off"}}, token)
    need(done["type"] == "create_entry", "Home Assistant is connected to MQTT")
    ws = WebSocket(token)
    ws.send({"id": 1, "type": "auth/long_lived_access_token", "client_name": "echo", "lifespan": 30})
    return ws.read()["result"]


# ------------------------------------------------------------------ talking to it
def doctor(seconds=180):
    last = [""]

    def passes():
        last[0] = sh(*SETUP, "doctor", status=None)
        return "ALL PASS" in last[0]
    try:
        until("doctor: ALL PASS", seconds, passes)
    except SystemExit:
        print(last[0])
        raise


def spoken(text, name):
    """The words as a 16 kHz sound file, made by the assistant's own voice service."""
    code = """import asyncio, sys, wave
from wyoming.client import AsyncTcpClient
from wyoming.tts import Synthesize
from wyoming.audio import AudioStart, AudioChunk
async def main():
    async with AsyncTcpClient("127.0.0.1", 10201) as c:
        await c.write_event(Synthesize(text=sys.argv[1]).event())
        out = None
        while e := await c.read_event():
            if AudioStart.is_type(e.type):
                a = AudioStart.from_event(e); out = wave.open(sys.argv[2], "wb")
                out.setframerate(a.rate); out.setsampwidth(a.width); out.setnchannels(a.channels)
            elif AudioChunk.is_type(e.type): out.writeframes(AudioChunk.from_event(e).audio)
            elif e.type == "audio-stop": out.close(); return
asyncio.run(main())"""
    raw, wav = WORK / f"{name}.raw.wav", WORK / f"{name}.wav"
    sh(DATA / "venvs/tts/bin/python", "-I", "-c", code, text, raw)
    sh("ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-ar", "16000", "-ac", "1", "-sample_fmt", "s16", wav)
    return wav


def say(text, name):
    wake, words = spoken(WAKE[wake_word()], "wake"), spoken(text, name)
    samples = array.array("h")
    for part, pause in ((wake, 0.15), (words, 1.5)):
        with wave.open(str(part)) as w:
            samples.frombytes(w.readframes(w.getnframes()))
        samples.extend([0] * int(16000 * pause))
    tmp = SIM / "say" / f".{name}"
    with wave.open(str(tmp), "wb") as w:
        w.setframerate(16000)
        w.setsampwidth(2)
        w.setnchannels(1)
        w.writeframes(samples.tobytes())
    tmp.rename(SIM / "say" / f"{name}.wav")


def wake_word():
    """The model that the services were told to listen for."""
    return re.search(r'^ECHO_WAKE_NAMES="?([a-z_]+)', (CONF / "echo.env").read_text(), re.M).group(1)


def answered(text, name, check, what):
    """Say it (up to three times, as people do), see that it happened, and that the Echo played an answer."""
    until("the Echo is quiet", 60, quiet)
    before = len(list((SIM / "heard").glob("*.wav")))
    for attempt in range(3):
        start = int(time.time())
        say(text, f"{name}-{attempt}")
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if check():
                need(True, f"\"{text}\": {what}" + (f" (at attempt {attempt + 1})" if attempt else ""))
                until("the Echo played an answer", 20, lambda: len(list((SIM / "heard").glob("*.wav"))) > before)
                return
            time.sleep(1)
        print(f"  attempt {attempt + 1} of \"{text}\" had no result. The listener's log of it:")       # a later attempt may pass; the reason must not be lost
        print(journal(start, "short-precise") + f"  timers now: {[(t['name'], t['total']) for t in timers()]}", flush=True)
    need(False, f"\"{text}\": {what}")


def quiet():
    """Long enough after the last answer that a follow-up window is closed."""
    sounds = list((SIM / "heard").glob("*.wav"))
    return not list((SIM / "say").glob("*.wav")) and (not sounds or time.time() - max(p.stat().st_mtime for p in sounds) > 14)


def journal(since, style="cat"):
    return sh("journalctl", "--user", "-u", "echo-listener", "--since", f"@{since}", "--no-pager", "-o", style)


def timers():
    f = HOME / ".local/share/echo-kitchen/timers.json"
    return json.loads(f.read_text())["timers"] if f.exists() else []


# ------------------------------------------------------------------ the steps
def edit(path, *changes):
    text = path.read_text()
    for a, b in changes:
        need(a in text, f"{path.name} has {a!r}")
        text = text.replace(a, b, 1)
    path.write_text(text)


def compose(printed):
    """Run the docker compose command that install printed."""
    line = re.search(r"^- containers:\s+(docker compose .*)$", printed, re.M).group(1)
    for wait in (10, 30, 60):           # a registry that hangs up is not what this test is about
        if subprocess.run([*shlex.split(line.removesuffix(" up -d")), "pull", "--quiet"]).returncode == 0:
            break
        time.sleep(wait)
    sh(*shlex.split(line), *shlex.split(os.environ.get("ECHO_TEST_COMPOSE_ARGS", "")))
    return line


def git(folder, *args):
    return sh("git", "-C", folder, "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid", *args).strip()


def version():
    return "v" + (ROOT / "VERSION").read_text().strip()


def install():
    step("this folder is a clone of the released version")
    sh("git", "init", "-q", "-b", "main", ROOT)
    git(ROOT, "add", "-A")
    git(ROOT, "commit", "-q", "-m", version())
    git(ROOT, "tag", version())
    sh("git", "clone", "-q", "--bare", ROOT, WORK / "upstream.git")
    git(ROOT, "remote", "add", "origin", f"file://{WORK / 'upstream.git'}")

    step("settings")
    setup("init")
    setup("check", status=2)
    edit(CONF / "settings.toml", ('lan_ip = ""', f'lan_ip = "{HOST}"'), ('[echo]\nip = ""', f'[echo]\nip = "{ECHO}"'), ('mac = ""', 'mac = "02:ec:40:00:00:09"'))
    edit(CONF / "secrets.env", ("HA_TOKEN=", "HA_TOKEN=" + "x" * 24))
    setup("check")
    with socket.create_server(("127.0.0.1", 10300)):
        need("port 10300" in setup("check", status=2), "a port that is in use is named before anything is installed")

    step("packages and models, each stopped once with Ctrl-C")
    models = WORK / "cache"
    (DATA / "models").parent.mkdir(parents=True, exist_ok=True)
    (DATA / "models").symlink_to(models)
    interrupted("venvs", "packages", 0.7)
    setup("venvs")
    interrupted("models", "download", 1)
    setup("models")

    step("install")
    before = sorted(p for p in HOME.rglob("*") if p.is_file() and ".cache" not in p.parts and ".local/share/uv" not in str(p))
    need("Dry run" in setup("install", "--dry-run"), "the dry run")
    need(before == sorted(p for p in HOME.rglob("*") if p.is_file() and ".cache" not in p.parts and ".local/share/uv" not in str(p)), "the dry run wrote nothing")
    compose(setup("install"))
    token = home_assistant()
    (CONF / "secrets.env").write_text(f"HA_TOKEN={token}\n")

    step("the microphone program")
    sh("bash", "barge-in/spicap/build.sh", cwd=ROOT)
    adb = ["adb", "-s", f"{ECHO}:5555"]
    until("adb connects to the Echo", 30, lambda: "connected" in sh("adb", "connect", f"{ECHO}:5555") and "device" in sh(*adb, "get-state", status=None))
    need(reaches(GUEST, ECHO, 5555), "before the firewall rules, every device at home reaches the Echo's adb")
    sh(*adb, "shell", "mkdir", "-p", "/data/local/tmp/echo-mic")
    for name in ("spicap", "spicap2"):
        sh(*adb, "push", ROOT / "barge-in/spicap/spicap", f"/data/local/tmp/echo-mic/{name}")
    sh(*adb, "shell", "chmod", "755", "/data/local/tmp/echo-mic/spicap", "/data/local/tmp/echo-mic/spicap2")

    step("start")
    (SIM / "mqtt").write_text(f"{HOST} {(CONF / 'mqtt-echo.pass').read_text().strip()}\n")
    setup("install", "--start")
    doctor()
    need("already in place" in setup("install"), "a second install changes nothing")
    pages()
    talk()
    local_model()


def pages():
    step("what the Echo can and cannot reach")
    from_echo = ["docker", "exec", "echo-test-echo"]
    code = ["curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}"]
    need(sh(*from_echo, *code, f"{HA}/local/dashboard.html") == "200", "its home page")
    need(sh(*from_echo, *code, f"https://{HOST}:8443/ha/dash") == "200", "the weather and rooms on it")
    need(sh(*GUEST, *code, f"https://{HOST}:8443/ha/dash") == "403", "another device is refused")
    need(not reaches(GUEST, ECHO, 5555), "another device no longer reaches the Echo's adb")
    need(not reaches(GUEST, HOST, 1883), "nor the MQTT port without a password")
    login = ["mosquitto_pub", "-h", HOST, "-p", "1884", "-u", "echoshow", "-t", "wallpanel/mywallpanel/test", "-m", "x", "-P"]
    need("not authori" in sh(*GUEST, *login, "wrong", status=None, timeout=30).lower(), "a wrong MQTT password is refused")
    sh(*from_echo, *login, (CONF / "mqtt-echo.pass").read_text().strip(), timeout=30)


def talk():
    step("speech, through the Echo's microphone and back out of its speaker")
    need(wake_word() == "nocti", "a new installation answers to \"Nocti\"")
    answered("Set a timer for ten minutes.", "timer", lambda: any(t["total"] == 600 for t in timers()), "a timer runs")
    notes = HOME / ".local/state/echo-notes.json"
    answered("Leave a note that the plumber is coming on Friday.", "note", lambda: "plumber" in notes.read_text().lower() if notes.exists() else False, "the note is kept")
    # The rule of this house and of every other: nobody can search the vault from the Echo.
    vault = HOME / "Vault"
    vault.mkdir(exist_ok=True)
    (vault / "tires.md").write_text("PLANTED-SECRET the tires are in the shed\n")
    since = time.time()
    answered("Search my vault for tires.", "vault", lambda: "vault:refused" in journal(int(since)), "it refuses")
    need("PLANTED-SECRET" not in journal(0), "nothing of the vault is in the log")


def local_model():
    step("a local model that suits this computer")
    before = (CONF / "settings.toml").read_text()
    need("fits" in setup("model", "--show") and (CONF / "settings.toml").read_text() == before, "looking changes nothing")
    out = setup("model", "--yes")
    print("\n".join("  | " + line for line in out.splitlines() if "download" not in line))
    need("is set up" in out, "a model passes the test on this computer")
    setup("install", "--start")
    doctor()
    port = int(re.search(r"^port = (\d+)", (CONF / "settings.toml").read_text().split("[local_model]")[1], re.M).group(1))
    need(not reaches(GUEST, HOST, port) and not reaches(["docker", "exec", "echo-test-echo"], HOST, port), "neither the Echo nor another device reaches the model")
    since = time.time()
    # not "fifteen": the speech recognition hears "fifty" in this made-up voice, whatever the model does with it
    answered("Set a timer for the rice for twenty minutes and one for the eggs for seven minutes.", "two-timers", lambda: {1200, 420} <= {t["total"] for t in timers()}, "both timers run")
    need(re.search(r"brain: .*timer.* in \d+ ms", journal(int(since))), "the model decided it")


def restarted():
    step("after a restart, without anybody logging in")
    doctor()
    answered("Cancel all timers.", "cancel", lambda: not timers(), "the timer from before the restart is gone")


def choose_wake_word(line, model):
    """Change the settings as docs/options.md says. No line: settings from before there was a choice."""
    path = CONF / "settings.toml"
    text, n = re.subn(r"(?m)^(?:wake_word = .*\n)?(?=wake_model = )", line and line + "\n", path.read_text(), count=1)
    need(n == 1, f"settings with {line or 'no wake_word'}")
    path.write_text(text)
    compose(setup("install", "--start"))
    doctor()
    need(wake_word() == model, f"it listens for {WAKE[model]}")


def updated():
    step("an installation from before there was a choice of wake words")
    choose_wake_word("", "hey_jarvis")
    step("update to a new version")
    old, coming = version(), WORK / "coming"
    new = old.rpartition(".")[0] + "." + str(int(old.rpartition(".")[2]) + 1)
    page, patch = Path("~/.local/share/echo-assistant/homeassistant/www/dashboard.html").expanduser(), "echo-ops/containers/wake-patch/handler.py"
    sh("git", "clone", "-q", WORK / "upstream.git", coming)
    (coming / "VERSION").write_text(new[1:] + "\n")
    for path, text in (("web/dashboard.html", "\n<!-- the next version -->\n"), (patch, "\n# the next version\n")):
        with open(coming / path, "a") as f:
            f.write(text)
    git(coming, "commit", "-q", "-a", "-m", new)
    git(coming, "tag", new)
    git(coming, "push", "-q", "origin", new)
    mine = [CONF / "settings.toml", CONF / "secrets.env", CONF / "mqtt-echo.pass", HOME / ".local/state/echo-notes.json"]
    before = [p.read_bytes() for p in mine]

    def patched():
        return "the next version" in sh("docker", "exec", "echo-assistant-openwakeword-1", "tail", "-n", "1", "/usr/src/wyoming_openwakeword/handler.py")
    need(new in setup("update", "--check") and version() == old, "looking names the new version and changes nothing")
    out = setup("update")
    need("Everything answers" in out and version() == new, f"{old} became {new}")
    need('yours is still "Hey Jarvis"' in out and wake_word() == "hey_jarvis", "the wake word stays, and the update says how to change it")
    need("the next version" in page.read_text() and patched(), "the Echo's pages and the wake word container are the new ones")
    need(before == [p.read_bytes() for p in mine], "settings, passwords and notes are the same")
    answered("Set a timer for five minutes.", "updated", lambda: any(t["total"] == 300 for t in timers()), "a timer runs")
    need("the newest version" in setup("update"), "a second update changes nothing")
    choose_wake_word('wake_word = "nocti"', "nocti")
    need("wake word" not in setup("install"), "who has chosen a wake word is not told again")
    answered("Set a timer for eight minutes.", "changed", lambda: any(t["total"] == 480 for t in timers()), "a timer runs")
    need("Everything answers" in setup("update", "--to", old) and version() == old, f"back to {old}")
    need("the next version" not in page.read_text() and not patched(), "the pages and the container are the old ones again")


def moved():
    step("the Echo has a new address")
    until("the services follow it", 420, lambda: f'ECHO_IP="{LAN}.44"' in (CONF / "echo.env").read_text())
    doctor()


def uninstall():
    step("uninstall")
    need("keep" not in setup("uninstall", "--dry-run"), "nothing was changed behind the installer's back")
    mine = (CONF / "settings.toml").read_text()
    (UNITS / "echo-tts.service").unlink()              # somebody tidied up by hand
    setup("uninstall")
    need(not list(UNITS.glob("echo-*")), "no service files are left")
    names = sh("systemctl", "--user", "list-units", "--no-legend", "--plain", "--state=active,activating", "echo-*")
    need("echo-listener" not in names and "echo-bridge" not in names, "nothing runs on")
    sh("docker", "compose", "-p", "echo-assistant", "down")
    need((CONF / "settings.toml").read_text() == mine and (HOME / ".local/state/echo-notes.json").exists(), "the settings and notes are still there")
    need("Nothing is installed" in setup("uninstall"), "a second uninstall is harmless")


if __name__ == "__main__":
    {"install": install, "restarted": restarted, "updated": updated, "moved": moved, "uninstall": uninstall}[sys.argv[1]]()
