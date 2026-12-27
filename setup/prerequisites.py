"""Which Linux is this, and what does it still need? Used by echo_setup.py. Standard library only.

Nothing here installs or changes anything: it only says which command to run."""
import ctypes
import os
import shutil
import subprocess
from pathlib import Path

NAMES = {"arch": "Arch Linux", "debian": "Debian", "ubuntu": "Ubuntu"}
INSTALL = {"arch": "sudo pacman -S --needed", "debian": "sudo apt install", "ubuntu": "sudo apt install"}
APT = {"adb": "adb", "git": "git", "docker": "docker.io", "compose": "docker-compose-v2", "openssl": "openssl", "ffmpeg": "ffmpeg", "bwrap": "bubblewrap", "uv": "pipx", "vulkan": "libvulkan1"}
PACKAGES = {        # what is needed: the package that has it
    "arch": APT | {"adb": "android-tools", "docker": "docker", "compose": "docker-compose", "uv": "uv", "vulkan": "vulkan-icd-loader"},
    "debian": APT | {"docker": "docker.io docker-cli", "compose": "docker-compose"},
    "ubuntu": APT,
}
RESTART = "restart the computer (signing in again is not enough for the services)"


def distribution(path="/etc/os-release"):
    """arch, debian or ubuntu, also for systems made from them; None for another Linux."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return None
    info = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    for name in (info.get("ID", "") + " " + info.get("ID_LIKE", "")).replace('"', "").replace("'", "").split():
        if name in PACKAGES:
            return name
    return None


def how_to_get(things, distro):
    """The command that installs these things here."""
    if distro is None:
        return "install " + ", ".join(APT[t] if t != "uv" else "uv" for t in things) + " with your system's package manager (the names may differ)"
    packages = " ".join(dict.fromkeys(PACKAGES[distro][t] for t in things))
    then = " and then: pipx install uv" if "uv" in things and distro != "arch" else ""
    return f"on {NAMES[distro]}: {INSTALL[distro]} {packages}{then}"


def missing_programs():
    """One line for all the programs the installed system cannot do without."""
    gone = [p for p in ("adb", "docker", "openssl", "ffmpeg", "bwrap") if not shutil.which(p)]
    return [f"missing: {', '.join(gone)}; {how_to_get(gone, distribution())}"] if gone else []


def missing_uv():
    if shutil.which("uv"):
        return []
    if shutil.which("pipx") and distribution() != "arch":
        return ["missing: uv; run: pipx install uv   (if it is installed already, run: pipx ensurepath   and open a new terminal)"]
    return [f"missing: uv; {how_to_get(['uv'], distribution())}   (or see https://docs.astral.sh/uv/)"]


def docker_problems():
    """Is the compose plugin there, and may this user, and this user's services, use Docker?"""
    docker = shutil.which("docker")
    if not docker:
        return []           # missing_programs says so
    bad, distro = [], distribution()
    if _run("docker", "compose", "version").returncode:
        bad.append(f"missing: the compose plugin of docker; {how_to_get(['compose'], distro)}" + (" (Debian 13 or newer)" if distro == "debian" else ""))
    r = _run("docker", "info")
    if os.environ.get("DOCKER_HOST"):       # somebody's own arrangement: the advice below would be wrong for it
        return bad + (["docker does not answer at the address in DOCKER_HOST"] if r.returncode else [])
    if r.returncode and "permission denied" in (r.stdout + r.stderr).lower():
        bad.append(f'you may not use docker yet; run: sudo usermod -aG docker "$USER"   and {RESTART}')
    elif r.returncode:
        bad.append("docker does not answer; run: sudo systemctl enable --now docker")
    elif _run("systemctl", "--user", "is-system-running").stdout.strip() in ("running", "degraded") and _run(
            "systemd-run", "--user", "--quiet", "--wait", "--collect", docker, "info").returncode:
        bad.append(f"you may use docker, but your background services may not yet; {RESTART}")
    return bad


def vulkan_problem(pci=Path("/sys/bus/pci/devices")):
    """'' or what an NVIDIA or AMD graphics card still needs before the local model can use it. Asked only while setting up that model."""
    cards = []
    for d in pci.glob("*"):
        try:
            if (d / "class").read_text().startswith("0x03") and (vendor := (d / "vendor").read_text().strip()) in ("0x10de", "0x1002"):
                cards.append(vendor)
        except OSError:
            continue
    if not cards:
        return ""
    try:
        ctypes.CDLL("libvulkan.so.1")
    except OSError:
        return f"missing: the Vulkan library, which a graphics card needs here; {how_to_get(['vulkan'], distribution())}"
    return ""


def lingering():
    """Do this user's services start without a login?"""
    import pwd
    return Path("/var/lib/systemd/linger", pwd.getpwuid(os.getuid()).pw_name).exists()


def _run(*cmd):
    try:
        return subprocess.run(cmd, text=True, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))
