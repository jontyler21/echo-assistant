"""Import in every bench/harness AFTER importing echo_listener: makes any path to the real Echo fail loudly.

Blocks: adb (subprocess.run / Popen / asyncio subprocess with 'adb' anywhere in argv), MQTT publishes,
WallPanel page changes, spotify_echo's adb shell, and Spotify Web API writes (GET stays allowed).
Added 2026-11-23 after latency_bench.py's 'Open Spotify' case ran the real show_video() on the Echo.
"""
import asyncio
import subprocess


class EchoTouch(RuntimeError):
    pass


def _bad(argv):
    s = " ".join(map(str, argv if isinstance(argv, (list, tuple)) else [argv]))
    return "adb" in s.split() or s.startswith("adb") or "/adb " in s or "docker exec" in s


def install(L):
    real_run, real_popen = subprocess.run, subprocess.Popen
    real_aexec = asyncio.create_subprocess_exec

    def run(args, *a, **k):
        if _bad(args):
            raise EchoTouch(f"blocked subprocess {args!r}")
        return real_run(args, *a, **k)

    class Popen(real_popen):
        def __init__(self, args, *a, **k):
            if _bad(args):
                raise EchoTouch(f"blocked Popen {args!r}")
            super().__init__(args, *a, **k)

    async def aexec(*args, **k):
        if _bad(list(args)):
            raise EchoTouch(f"blocked async subprocess {args!r}")
        return await real_aexec(*args, **k)

    subprocess.run, subprocess.Popen, asyncio.create_subprocess_exec = run, Popen, aexec

    def blocked(name):
        def f(*a, **k):
            raise EchoTouch(f"blocked {name}")
        return f
    L.mqtt_publish = blocked("mqtt_publish")
    for n in ("_adb_run", "_adb_am_start", "navigate", "play_wav", "install_chime", "echo_play_started"):
        if hasattr(L, n):
            setattr(L, n, blocked(n))
    se = getattr(L, "spotify_echo", None)
    if se is not None:
        se._sh = blocked("spotify_echo._sh")
        try:
            import spotify_host as sh
            real_api = sh._api

            def api(method, path, params=None, body=None):
                if method != "GET":
                    raise EchoTouch(f"blocked Spotify {method} {path}")
                return real_api(method, path, params, body)
            sh._api = api
            if hasattr(sh, "_player"):
                sh._player = blocked("spotify_host._player")
        except ImportError:
            pass
    return L
