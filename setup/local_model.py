#!/usr/bin/env python3
"""The local model that decides what the assistant does: which one suits this computer, fetching it, testing it, running it.
echo_setup.py's "model" command uses it; echo-model.service calls `local_model.py warm PORT` after each start. Standard library only.

What suits a computer is settled in two steps. A rule over memory, processor and graphics card names the candidates, best first. Then
a short test on this very computer puts made-up requests (local_model_cases.json) to the candidate exactly as the assistant does, and
only a model that picks the right actions in time is switched on. A computer that is too slow keeps the fixed phrases and Home Assistant.

The model server listens on this computer only (127.0.0.1), and web pages open in a browser here may not read from it."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))         # echo-model.service runs this file with -I, which leaves its own folder out
import downloads  # noqa: E402
import prerequisites  # noqa: E402

CASES = ROOT / "setup" / "local_model_cases.json"
CONTEXT = 16384                 # instructions and tools take about 3,400 tokens; the rest is the conversation and data to put into words
OTHERS_MB = 4096                # what the rest of the assistant and the system need: speech recognition, the voice, Home Assistant
GPU_SPARE_MB = 512              # graphics memory left for the desktop


class Problem(Exception):
    """Something to tell the user, without a traceback."""


class Runtime(NamedTuple):
    tag: str
    url: str
    sha256: str
    size: int


class Model(NamedTuple):
    id: str
    title: str
    source: str                 # the publisher's own file, in one fixed version of their repository
    sha256: str
    size: int
    licence: str
    ram_mb: int                 # memory it needs without a graphics card, measured
    gpu_mb: int                 # graphics memory it takes
    cores: int                  # fewer real processor cores than this: do not offer it without a graphics card (99 = never)


# llama.cpp's own build for Linux. It works with and without a graphics card (Vulkan), and picks the code for this processor by itself.
RUNTIME = Runtime("b13704", "https://github.com/ggml-org/llama.cpp/releases/download/b13704/llama-b13704-bin-ubuntu-vulkan-x64.tar.gz",
                  "8aab45ec1acca854d2b2066b81394051ec609bfaaf3a6bf72ec8254ca161b497", 29_524_031)
HF = "https://huggingface.co/"
# Best first. Without a graphics card the first one chose no better than the second and took twice as long, so it is offered there only with --choose.
MODELS = (
    Model("nemotron-3.5-bolt-e4b", "Nemotron 3.5 Bolt E4B", HF + "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-4GB/resolve/f42033d1f1cbbb6c01610ee05d33644e7a611f49/Nemotron-3.5-Bolt-E4B-Q4_K_M.gguf",
          "813360d24b7a366bd376f6ad479d4064d33c00568a9ca69eee514832f31f6514", 6_180_446_624, "OpenMDW 1.1", 8500, 3700, 99),
    Model("gemma-4-e2b", "Gemma 4 E2B", HF + "google/gemma-4-E2B-it-qat-q4_0-gguf/resolve/675cff42a74c774d6cb76f76d8eacb49b48c9b93/gemma-4-E2B_q4_0-it.gguf",
          "fa401b55b07ee70a54c6dae3903c783a6e65064312529ea57175cb5f8dec6634", 3_349_516_256, "Apache 2.0", 3400, 1800, 2),
)
BY_ID = {m.id: m for m in MODELS}


# ------------------------------------------------------------------ this computer
class Machine(NamedTuple):
    ram_mb: int
    cores: int                  # real ones, not threads
    avx2: bool
    x86_64: bool = True


class Gpu(NamedTuple):
    id: str                     # the server's name for it, such as Vulkan0
    name: str
    total_mb: int
    free_mb: int


def machine(proc=Path("/proc"), cpus=Path("/sys/devices/system/cpu")):
    ram = re.search(r"^MemTotal:\s+(\d+) kB", (proc / "meminfo").read_text(), re.M)
    info = (proc / "cpuinfo").read_text()
    flags = re.search(r"^flags\s*:(.*)$", info, re.M)
    real = set()
    for p in cpus.glob("cpu[0-9]*/topology/thread_siblings_list"):
        try:
            real.add(p.read_text().strip())
        except OSError:         # a processor that is switched off
            continue
    return Machine(int(ram.group(1)) // 1024 if ram else 0, len(real) or max(1, (os.cpu_count() or 2) // 2), bool(flags) and " avx2" in flags.group(1), os.uname().machine == "x86_64")


def parse_devices(text, amd_vram=()):
    """`llama-server --list-devices` -> the separate graphics cards. A graphics chip that shares the computer's memory is left out: it is
    rarely faster than the processor, and its "memory" is the same memory counted twice."""
    out = []
    for m in re.finditer(r"^\s+(Vulkan\d+): (.+) \((\d+) MiB, (\d+) MiB free\)$", text, re.M):
        g = Gpu(m.group(1), m.group(2), int(m.group(3)), int(m.group(4)))
        own = "NVIDIA" in g.name or re.search(r"\bArc\b.*\b[AB]\d{2,3}\b", g.name) or any(v >= 2048 and abs(v - g.total_mb) <= v * 0.02 for v in amd_vram)
        if own:
            out.append(g)
    return sorted(out, key=lambda g: -g.free_mb)


def amd_vram(drm=Path("/sys/class/drm")):
    out = []
    for p in drm.glob("card[0-9]*/device/mem_info_vram_total"):
        try:
            out.append(int(p.read_text()) // (1 << 20))
        except (OSError, ValueError):
            continue
    return out


def gpus(server):
    try:
        r = subprocess.run([str(server), "--list-devices"], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return []
    if r.returncode:
        raise Problem("the model server does not run on this computer: " + (r.stderr.strip() or "it ended without a message")[-300:])
    return parse_devices(r.stdout, amd_vram())


class Pick(NamedTuple):
    model: Model
    device: str                 # "none" = the processor
    where: str                  # for people


def picks(mach, cards, only=None):
    """-> (candidates, best first; why each other model is left out)."""
    good, no = [], []
    for m in MODELS:
        if only and m.id != only:
            continue
        card = next((g for g in cards if g.free_mb >= m.gpu_mb + GPU_SPARE_MB), None)
        if card:
            good.append(Pick(m, card.id, card.name))
        elif not mach.x86_64 or not mach.avx2:
            no.append(f"{m.title}: this processor is too old for it (it has no AVX2)")
        elif mach.ram_mb < m.ram_mb + OTHERS_MB:
            no.append(f"{m.title}: needs a graphics card with {math.ceil((m.gpu_mb + GPU_SPARE_MB) / 1024)} GB free, or {math.ceil((m.ram_mb + OTHERS_MB) / 1024)} GB of memory; there are {mach.ram_mb / 1024:.0f} GB")
        elif mach.cores < m.cores and not only:
            no.append(f"{m.title}: too slow without a graphics card with {math.ceil((m.gpu_mb + GPU_SPARE_MB) / 1024)} GB free")
        else:
            good.append(Pick(m, "none", "the processor"))
    return good, no


def threads(mach):
    return max(2, min(mach.cores, 12))


def server_args(folder, model, device, port, n_threads):
    """The one way the model is started, in the test and in the service."""
    return [str(folder / "runtime" / RUNTIME.tag / "llama-server"), "--model", str(folder / f"{model.id}.gguf"), "--alias", model.id,
            "--host", "127.0.0.1", "--port", str(port), "--cors-origins", "localhost", "--no-ui", "--offline",
            "--ctx-size", str(CONTEXT), "--parallel", "1", "--threads", str(n_threads), "--device", device, "--gpu-layers", "0" if device == "none" else "all",
            "--cache-ram", "1024", "--ctx-checkpoints", "8", "--jinja", "--log-verbosity", "2",
            "--reasoning-budget", "0"]          # some models think first even when asked not to: half a minute lost without a graphics card


# ------------------------------------------------------------------ fetching
def fetch(source, sha256, size, dest, say=print):
    if dest.exists() and downloads.file_digest(dest) == sha256:
        say(f"ok       {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        downloads.fetch(source, dest, sha256, size, say=say)
    except downloads.DownloadError as e:
        raise Problem(str(e)) from None


def fetch_runtime(folder, say=print):
    """-> the llama-server program, unpacked into its own folder."""
    home = folder / "runtime" / RUNTIME.tag
    server = home / "llama-server"
    if server.exists():
        say(f"ok       {home}")
        return server
    tar = folder / "runtime" / f"{RUNTIME.tag}.tar.gz"
    fetch(RUNTIME.url, RUNTIME.sha256, RUNTIME.size, tar, say)
    tmp = Path(tempfile.mkdtemp(dir=folder / "runtime", prefix=".unpack-"))
    try:
        with tarfile.open(tar) as t:
            t.extractall(tmp, filter="data")            # refuses links and names that lead outside
        inner = next((p.parent for p in tmp.rglob("llama-server") if p.is_file()), None)
        if inner is None:
            raise Problem("the model server's archive holds no llama-server")
        os.replace(inner, home)
    except (tarfile.TarError, OSError) as e:
        raise Problem(f"the model server could not be unpacked: {e}") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    tar.unlink()
    say(f"ok       {home}")
    return server


# ------------------------------------------------------------------ talking to it the way the assistant does
def brain():
    """The assistant's own code for asking the model. It reads its switches from the environment; asking needs none of them."""
    sys.path.insert(0, str(ROOT / "echo-listener"))
    try:
        import echo_brain
    finally:
        sys.path.pop(0)
    return echo_brain


def post(port, body, timeout):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("POST", "/v1/chat/completions", json.dumps({"model": "local", **body}), {"Content-Type": "application/json"})
        r = c.getresponse()
        d = r.read()
        if r.status != 200:
            raise OSError(f"HTTP {r.status}: {d[:200]!r}")
        return json.loads(d)
    finally:
        c.close()


def warm(port, timeout=600):
    """Lets the server read each fixed instruction once. It keeps them, so requests start with only the new words left to read. Without a
    graphics card this first reading takes a minute, far longer than the assistant waits for an answer."""
    b = brain()
    quiet = {"temperature": 0, "max_tokens": 1, "chat_template_kwargs": {"enable_thinking": False}}
    for system in (b.WORD_SYSTEM, b.echo_local_tier.SYSTEM):
        post(port, {"messages": [{"role": "system", "content": system}, {"role": "user", "content": "Hello."}], **quiet}, timeout)
    post(port, {"messages": b.messages("Hello."), "tools": b.TOOLS, "tool_choice": "required", **quiet}, timeout)


def same(want, got):
    if isinstance(want, list):
        return isinstance(got, list) and len(got) == len(want) and all(any(same(w, g) for g in got) for w in want)
    if isinstance(want, str) and want.startswith("~"):
        return re.search(want[1:], str(got or ""), re.I) is not None
    return got == want


def right(expect, calls):
    """expect: the accepted answers; each is a list of [tool, arguments that matter]."""
    return any(len(a) == len(calls) and all(c.name == name and all(same(v, c.args.get(k)) for k, v in args.items()) for (name, args), c in zip(a, calls)) for a in expect)


def situation(case, b):
    """What the listener would report with this request (echo_actions.facts)."""
    f = case.get("facts", [])
    timers = [x for x in f if x.startswith("timers:")] or ["no timers"]
    music = [x for x in f if x.startswith("music")] or ["no music"]
    return [b.OPEN_MIC, *timers, *music, *(x for x in f if x not in timers and x not in music)]


class Result(NamedTuple):
    actions: int
    actions_of: int
    talk: int
    talk_of: int
    typical_s: float
    slow_s: float               # nine of ten requests are answered within this
    longest_s: float            # the longest answer that was right
    wrong: tuple = ()


ACTIONS_OK, TALK_OK, TYPICAL_S, SLOW_S = 0.85, 0.6, 4.0, 8.0


def verdict(r):
    """'' when the model is good enough to decide what the assistant does, or why not."""
    if r.actions < ACTIONS_OK * r.actions_of:
        return f"it chose the right action for only {r.actions} of {r.actions_of} requests"
    if r.talk < TALK_OK * r.talk_of:
        return f"it stayed quiet for only {r.talk} of {r.talk_of} remarks that were not meant for it"
    if r.typical_s > TYPICAL_S or r.slow_s > SLOW_S:
        return f"it is too slow here: {r.typical_s:.1f} seconds for a typical request, {r.slow_s:.1f} for a slow one"
    return ""


def waits(r):
    """How long the assistant should wait for one answer before the fixed phrases take over: 4 seconds, more on a slow computer.
    Enough for the longest answer that was right, such as two timers at once: the fixed phrases cannot do that one.
    Half as much again, because the speech programs share the processor with it in real use."""
    return max(4, min(int(SLOW_S), int(r.longest_s * 1.5) + 1))


def examine(port, quick=True, say=print, timeout=30.0):
    b = brain()
    cases = [c for c in json.loads(CASES.read_text())["cases"] if c.get("quick") or not quick]
    now, times, wrong, count = dt.datetime(2026, 12, 23, 17, 5), [], [], {True: [0, 0], False: [0, 0]}
    longest = 0.0
    for n, c in enumerate(cases, 1):
        history = [m for said, reply in c.get("history", []) for m in ({"role": "user", "content": said}, {"role": "assistant", "content": reply})]
        t0 = time.monotonic()
        try:
            calls = b.decide(lambda body: post(port, body, timeout), c["text"], history, now, situation(c, b))
            good, got = right(c["expect"], calls), ", ".join(map(repr, calls))
        except b.Bad as e:
            good, got = False, f"no usable answer ({e})"
        except TimeoutError:
            good, got = False, f"no answer in {timeout:.0f} seconds"
        times.append(time.monotonic() - t0)
        talk = c["expect"] == [[["ignore", {}]]]
        count[talk][0] += good
        count[talk][1] += 1
        if good:
            longest = max(longest, times[-1])
        else:
            wrong.append(f'"{c["text"]}" -> {got}')
        if n % 7 == 0:
            say(f"         {n} of {len(cases)}")
        if n == 7 and sorted(times)[3] > 2 * TYPICAL_S:
            say("         far too slow; stopping the test early")
            break
    times.sort()
    return Result(*count[False], *count[True], times[len(times) // 2], times[min(len(times) - 1, int(len(times) * 0.9))], longest, tuple(wrong))


def free_port(first=8080):
    for port in range(first, first + 40):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise Problem(f"no free port from {first} to {first + 39}")


class Server:
    """The model running for the length of a test."""

    def __init__(self, folder, pick, n_threads):
        self.port = free_port(18080)
        self.log = tempfile.TemporaryFile("w+")
        self.p = subprocess.Popen(server_args(folder, pick.model, pick.device, self.port, n_threads), stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def __enter__(self):
        try:
            self.ready()
        except BaseException:
            self.__exit__()
            raise
        return self

    def ready(self, limit=300):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if self.p.poll() is not None:
                self.log.seek(0)
                raise Problem("the model server stopped: " + self.log.read().strip()[-400:])
            if healthy(self.port):
                return
            time.sleep(0.3)
        raise Problem(f"the model was not ready after {limit} seconds")

    def __exit__(self, *_exc):
        self.p.terminate()
        try:
            self.p.wait(20)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        self.log.close()


def healthy(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        c.request("GET", "/health")
        return c.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        c.close()


# ------------------------------------------------------------------ remembering the choice
def read_note(conf):
    """What the test settled for this computer: {model, device, threads, wait_s, ...}, or {}."""
    try:
        d = json.loads((conf / "local-model.json").read_text())
        ok = d["model"] in BY_ID and re.fullmatch(r"none|Vulkan\d+", d["device"]) and type(d["threads"]) is int and type(d["wait_s"]) is int and 1 <= d["wait_s"] <= 30
        return d if ok else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def changed_settings(text, new):
    """settings.toml's text with [local_model] set to `new`, everything else untouched, comments too."""
    was = tomllib.loads(text)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    start = next((i for i, l in enumerate(lines) if re.match(r"\s*\[local_model\]\s*(#.*)?$", l)), None)
    if start is None:
        lines += ["\n", "[local_model]\n"]
        start = len(lines) - 1
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
    for k, v in new.items():
        val = json.dumps(v)
        for i in range(start + 1, end):
            m = re.match(rf'(\s*{k}\s*=\s*)("[^"]*"|\'[^\']*\'|[^\s#]+)(.*)$', lines[i])
            if m:
                lines[i] = m.group(1) + val + m.group(3) + "\n"
                break
        else:
            lines.insert(start + 1, f"{k} = {val}\n")
            end += 1
    out = "".join(lines)
    try:
        now = tomllib.loads(out)
    except tomllib.TOMLDecodeError:
        now = None
    want = was | {"local_model": was.get("local_model", {}) | new}
    if now != want:
        raise Problem("settings.toml is written in a way this command cannot change safely. Put this under [local_model] yourself:\n" + "\n".join(f"  {k} = {json.dumps(v)}" for k, v in new.items()))
    return out


# ------------------------------------------------------------------ the command
def ask(question):
    if not sys.stdin.isatty():
        raise Problem("this asks a question; answer it in a terminal, or add --yes to accept what is suggested")
    return input(question + " [Y/n] ").strip().lower() in ("", "y", "yes")


def command(a, cfg, conf, write, say=print):
    """a: yes, choose, show, test, off. write(path, bytes, mode): the installer's own safe write. -> True when the settings were changed."""
    folder = Path(cfg["host"]["data_dir"]).expanduser() / "models" / "llm"
    lm, path = cfg["local_model"], conf / "settings.toml"

    def settings(**new):
        text = path.read_text()
        out = changed_settings(text, new)
        if out == text:
            return False
        write(path, out.encode(), path.stat().st_mode & 0o777)
        say(f"changed  {path}: " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in new.items()) + " under [local_model]")
        return True

    if a.off:
        return settings(enabled=False)
    if a.test:
        return run_again(cfg, say, quick=False)
    if lm["enabled"] and lm["server"] == "own" and not a.show:
        raise Problem("the settings already use a model server of your own. To let this command set one up instead, put enabled = false under [local_model] first")
    mach = machine()
    say(f"this computer: {mach.ram_mb / 1024:.0f} GB of memory, {mach.cores} processor cores" + ("" if mach.avx2 else ", an older processor without AVX2"))
    server = folder / "runtime" / RUNTIME.tag / "llama-server"
    if a.show and not server.exists():
        cards = []
        say("graphics card: not looked at yet; that needs the model server, a 30 MB download that `model` makes")
    else:
        if not a.show:
            server = fetch_runtime(folder, say)
        cards = gpus(server)
        say("graphics card: " + ("; ".join(f"{g.name}, {g.free_mb / 1024:.1f} of {g.total_mb / 1024:.1f} GB free" for g in cards) or "none that helps here"))
        if not cards and (needs := prerequisites.vulkan_problem()):
            say("  " + needs)
    good, no = picks(mach, cards, a.choose)
    for p in good:
        say(f"  fits   {p.model.title} on {p.where}: {p.model.size / 1e9:.1f} GB to download, licence {p.model.licence}")
    for why in no:
        say(f"  no     {why}")
    if a.show:
        return False
    for p in good:
        if not a.yes and not ask(f"Download {p.model.title} ({p.model.size / 1e9:.1f} GB, {p.model.licence}) and test it here?"):
            continue
        fetch(p.model.source, p.model.sha256, p.model.size, folder / f"{p.model.id}.gguf", say)
        n = threads(mach)
        say(f"testing  {p.model.title} on {p.where}: made-up requests, nothing is carried out. This takes a few minutes without a graphics card")
        try:
            with Server(folder, p, n) as s:
                warm(s.port)
                r = examine(s.port, say=say)
        except (Problem, OSError) as e:
            say(f"  no     {p.model.title} does not run here: {e}")
            continue
        report(r, say)
        why = verdict(r)
        if why:
            say(f"  no     {p.model.title}: {why}")
            continue
        note = {"model": p.model.id, "device": p.device, "threads": n, "wait_s": waits(r), "typical_s": round(r.typical_s, 2), "right": f"{r.actions}/{r.actions_of}", "quiet": f"{r.talk}/{r.talk_of}", "runtime": RUNTIME.tag}
        write(conf / "local-model.json", json.dumps(note, indent=1).encode() + b"\n", 0o644)
        port = lm["port"] if lm["enabled"] and lm["server"] == "builtin" else free_port(lm["port"])
        settings(enabled=True, server="builtin", port=port, model=p.model.id)
        say(f"{p.model.title} is set up. Start it with: python3 setup/echo_setup.py install --start")
        return True
    say("No local model was switched on." + (" The ones that fit were declined or did not pass the test." if good else " This computer is not strong enough for one that decides reliably.")
        + "\nThe assistant still works: fixed phrases and Home Assistant, and Claude for questions if you switch it on.")
    return False


def report(r, say):
    say(f"  right action {r.actions} of {r.actions_of}; quiet when not addressed {r.talk} of {r.talk_of}; typical answer {r.typical_s:.1f} s, nine of ten within {r.slow_s:.1f} s, the longest right one {r.longest_s:.1f} s")
    for w in r.wrong:
        say(f"    missed {w}")


def run_again(cfg, say, quick):
    port = cfg["local_model"]["port"]
    if not cfg["local_model"]["enabled"] or not healthy(port):
        raise Problem(f"no local model answers on port {port}; set one up with: python3 setup/echo_setup.py model")
    say("testing the running model with every made-up request; the assistant is slower to answer while this runs")
    r = examine(port, quick, say)
    report(r, say)
    say("It passes." if not verdict(r) else "It does not pass: " + verdict(r))
    return False


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "warm" or not sys.argv[2].isdigit():
        raise SystemExit("usage: local_model.py warm PORT")
    for _ in range(600):
        if healthy(int(sys.argv[2])):
            break
        time.sleep(0.5)
    warm(int(sys.argv[2]))
