"""Is this computer ready for the Echo assistant? Questions about the machine itself: address, ports, disk, processor, service manager.
Which programs and packages are missing is not asked here. Nothing here changes anything, and a question that cannot be answered is no problem."""
import errno
import platform
import re
import shutil
import socket
import subprocess
from pathlib import Path

PROJECT = "echo-assistant"          # the name in setup/templates/compose.yaml
INSTALL_BYTES = 6 * 10 ** 9         # models, packages and container images


def ports(lan_ip, home_assistant, phone, camera, model=None):
    """(what it is for, address, port, the container or service that opens it)"""
    out = [("speech to text", "127.0.0.1", 10300, "whisper"), ("wake word", "127.0.0.1", 10400, "openwakeword"), ("MQTT on this computer", "127.0.0.1", 1883, "mosquitto"),
           ("the Echo's MQTT", lan_ip, 1884, "mosquitto"), ("the Echo's pages", "127.0.0.1", 8443, "nginx"), ("the Echo's pages", lan_ip, 8443, "nginx"),
           ("voice", "127.0.0.1", 10201, "echo-tts.service"), ("bridge", "127.0.0.1", 5100, "echo-bridge.service"), ("bridge", "127.0.0.1", 5101, "echo-bridge.service")]
    out += [("Home Assistant", "0.0.0.0", 8123, "homeassistant")] * home_assistant
    out += [("phone remote", "127.0.0.1", 5190, "echo-phone-remote.service")] * phone
    out += [("local model", "127.0.0.1", model, "echo-model.service")] * (model is not None)
    return out + [("camera", "127.0.0.1", 5191, "echo-dog-camera.service")] * camera


def busy_ports(wanted):
    """The ports that something other than our own running parts already uses, as sentences."""
    ours = None
    out = []
    for name, address, port, owner in wanted:
        if not _taken(address, port):
            continue
        if owner.endswith(".service"):
            if _run("systemctl", "--user", "--quiet", "is-active", owner) is not None:
                continue
        else:
            if ours is None:
                ours = (_run("docker", "ps", "--filter", f"label=com.docker.compose.project={PROJECT}", "--format", '{{.Label "com.docker.compose.service"}}') or "").split()
            if owner in ours:
                continue
        out.append(f"port {port} on {address} is needed for {name}, but another program uses it (sudo ss -ltnp 'sport = :{port}' shows which one)")
    return out


def _taken(address, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)      # a port that was closed a moment ago is free
        try:
            s.bind((address, port))
            s.listen(1)
        except OSError as e:
            return e.errno == errno.EADDRINUSE                       # an address that is not ours is address_problem's business
    return False


def address_problem(lan_ip):
    own = re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", _run("ip", "-4", "-o", "addr", "show", "scope", "global") or "")
    if not own or lan_ip in own:
        return None
    return f"[host] lan_ip is {lan_ip}, but this computer has {', '.join(own)}. The Echo's pages and MQTT cannot start on an address that it does not have"


def space_problem(folder, need=INSTALL_BYTES):
    folder = Path(folder)
    while not folder.exists():
        folder = folder.parent
    free = shutil.disk_usage(folder).free
    return None if free >= need else f"{folder} has {free / 1e9:.1f} GB free; a complete installation needs about {need / 1e9:.0f} GB"


def processor_problem(machine=None):
    machine = machine or platform.machine()
    return None if machine == "x86_64" else f"this computer's processor is {machine}; the pinned packages and containers are for x86_64 only"


def session_problem():
    """Can we reach this user's service manager? Not after su or sudo, and not in some containers."""
    if _run("systemctl", "--user", "show-environment") is not None:
        return None
    return ("your user's service manager does not answer (systemctl --user). Please log in to this computer directly or over ssh as this user, not with su or sudo, "
            "and run the command again")


def _run(*cmd):
    """The program's output, or None when it failed, is missing or hangs."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None
