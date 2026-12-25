"""WallPanel's part: log in to MQTT with the Echo's own password, open pages, and fetch and "play" every sound it is told to."""
import json, os, subprocess, time, urllib.request
from pathlib import Path

SIM = Path("/sim")


def play(url, n):
    with urllib.request.urlopen(url, timeout=10) as r:
        sound = r.read()
    now = time.time()
    stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(now)) + f":{int(now * 1000) % 1000:03d}"
    with open(SIM / "played", "a") as f:
        f.write(f"{stamp} new player piid:{n} uid/pid:{os.getuid()}/{os.getpid()} type:android.media.MediaPlayer\n{stamp} player piid:{n} state:started\n")
    tmp = SIM / "heard" / f".{n}"
    tmp.write_bytes(sound)
    tmp.rename(SIM / "heard" / f"{n:04d}.wav")


def main():
    n = 0
    while True:
        try:
            host, password = (SIM / "mqtt").read_text().split()
        except (OSError, ValueError):
            time.sleep(1)
            continue
        with subprocess.Popen(["mosquitto_sub", "-h", host, "-p", "1884", "-u", "echoshow", "-P", password, "-i", "echoshow5", "-t", "wallpanel/mywallpanel/command"], stdout=subprocess.PIPE, text=True) as p:
            for line in p.stdout:
                try:
                    command = json.loads(line)
                    if "url" in command:
                        (SIM / "page").write_text(command["url"])
                    if "audio" in command:
                        n += 1
                        play(command["audio"], n)
                except (ValueError, OSError) as e:
                    print(f"wallpanel: {type(e).__name__}: {e}", flush=True)
        time.sleep(1)


main()
