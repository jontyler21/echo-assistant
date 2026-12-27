# Installing

Do [echo.md](echo.md) first. The addresses here are examples: 10.0.0.5 is the computer and 10.0.0.9 the Echo.

## 1. Programs on the computer

Docker with the compose plugin, adb, bubblewrap, curl, git, ffmpeg, ImageMagick, openssl, qrencode, speexdsp, uv, clang and lld.

**Ubuntu 26.04**

    sudo apt install docker.io docker-compose-v2 adb bubblewrap curl git ffmpeg imagemagick openssl qrencode libspeexdsp1 clang lld pipx
    pipx install uv
    pipx ensurepath

**Debian 13**

    sudo apt install docker.io docker-cli docker-compose adb bubblewrap curl git ffmpeg imagemagick openssl qrencode libspeexdsp1 clang lld pipx
    pipx install uv
    pipx ensurepath

**Arch Linux**

    sudo pacman -S docker docker-compose android-tools bubblewrap curl git ffmpeg imagemagick openssl qrencode speexdsp uv clang lld
    sudo systemctl enable --now docker

Ubuntu and Debian have no `uv` package; `pipx` gets it from its makers on PyPI, for your user only. `uv` later downloads its own Python 3.14 if your system has
another one. Your system's Python stays as it is; it has to be 3.11 or newer. Docker's own packages from docker.com, its snap version and
its rootless mode were not tried.

**On all of them**, let your user use Docker, let the services start without you logging in, and restart the computer:

    sudo usermod -aG docker "$USER"
    sudo loginctl enable-linger "$USER"
    sudo reboot

Being in the `docker` group is as good as being root on this computer. The restart matters: signing out and in again is not enough for the services.

Use a firewall on the computer. Let the Echo's address in to TCP ports 8123, 8443 and 1884, and the devices you use Home Assistant from in to 8123.
Without one, everybody on your network can reach Home Assistant's login page and the files of the Echo's pages, the last spoken reply included.
Ubuntu's firewall, `ufw`, is off until you turn it on, and Debian comes without one. If `ufw` is on, the Echo needs this, with its own address:

    sudo ufw allow from 10.0.0.9 to any port 8123,8443 proto tcp

and the same for port 8123 from each device you use Home Assistant from. `ufw` has no say over 1884, because
[Docker opens its published ports past it](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw). That port wants the password from step 7.

Get the released version, into a folder without spaces in its path:

    git clone --branch v0.9.0 https://github.com/jontyler21/echo-assistant
    cd echo-assistant

Keep that folder: the services run from it, and updates arrive in it. Run all commands of this guide there.

## 2. Settings

    python3 setup/echo_setup.py init

Fill in `~/.config/echo-assistant/settings.toml`. Only the two addresses are required; start with every optional part off and add them one at a time.
`secrets.env` next to it needs a Home Assistant token. If you have no Home Assistant yet, put 20 or more letters there for now and replace them in step 5.

    python3 setup/echo_setup.py check

It also looks for the programs from step 1, and names the command for your system if something is missing. The installer never runs `sudo` itself.
Then it looks at the computer: free ports, disk space, processor, and whether `lan_ip` is really this computer's address.

## 3. Packages and models

    python3 setup/echo_setup.py venvs
    python3 setup/echo_setup.py models

About 1 GB. Every file is compared with a checksum, and one that does not match is not kept. A cut connection goes on where it stopped. You can stop
any of these commands with Ctrl-C and run it again; `venvs` also repairs an environment that is broken.

### A local model, if this computer can run one

    python3 setup/echo_setup.py model

This model decides what you want and which action to take, answers simple questions itself, and stays quiet when you were not talking to it. Without
one, Jarvis understands a fixed set of phrases and what Home Assistant understands.

The command looks at the memory, processor and graphics card, names what fits, and asks before it downloads anything. Then it tests the model
here with 36 made-up requests, as the assistant would ask them; nothing is carried out. It switches the model on only if it picks the right actions
fast enough. If one is too slow or too inaccurate, it tries the next smaller one. If none passes, it says so and changes nothing. You can do this step
later, too.

| This computer | What is tried first |
|---|---|
| NVIDIA, AMD or Intel Arc graphics card with 5 GB free | Nemotron 3.5 Bolt E4B (6.2 GB to download) |
| such a card with 3 GB free | Gemma 4 E2B (3.3 GB) |
| no such card, at least 8 GB of memory and 2 processor cores | Gemma 4 E2B |
| less, or a processor without AVX2 (older than about 2013) | none: fixed phrases |

What these limits rest on, from December 2026:

- **Measured** on one computer with an Intel i5-12600KF and an NVIDIA RTX 3090 Ti. On the card a typical request took 0.1 to 0.2 seconds. Bolt E4B used 3.6 GB of
  its memory and Gemma 4 E2B 1.7 GB. Gemma 4 E2B chose the right action for 21 of 22 requests in every run.
- **Measured** on GitHub's test computers, with two cores, 16 GB of memory and no graphics card: Gemma 4 E2B took 0.9 to 2.2 seconds for a typical request and up to 7 for two timers at once.
- **Imitated** on the same computer, by allowing the model fewer cores and less memory: 2, 4 and 6 cores, and computers with 8 and 16 GB. Gemma 4 E2B took
  0.9 to 1.9 seconds for a typical request. Bolt E4B took 2 to 3.3 seconds and chose no better there, so without a graphics card it is only used if you ask for
  it with `--choose nemotron-3.5-bolt-e4b`. A real small computer is probably slower than its imitation.
- **Not tried:** AMD and Intel graphics cards, older or smaller NVIDIA cards, and AMD processors. The test on your computer decides there, as everywhere.
- **No model is perfect at staying quiet.** With the follow-up microphone open, the models alone take about four in ten remarks between people for a request.
  So Jarvis also looks at how unsure the model was and how the sentence is worded, and stays silent when the two together speak against a request. Measured on GitHub's test
  computers with 320 remarks and 650 requests that were not used to build this:

  | | reacted to a remark: model alone | now | missed a request: model alone | now |
  |---|---|---|---|---|
  | Gemma 4 E2B | 128 of 320 | 34 | 36 of 650 | 29 |
  | Nemotron 3.5 Bolt E4B | 137 of 320 | 77 | 7 of 650 | 8 |

  A typical answer took less than 0.1 seconds longer. These were typed sentences, not recordings of a real room. After a tap on the screen, or with "Jarvis" in the
  sentence, the model decides alone. `python3 tests/talk/measure.py --help` says how to measure again.

`model --show` only looks. `model --choose` takes another model than the one suggested. `model --test` runs all made-up requests against the
running model. `model --off` goes back to the fixed phrases; run `install --start` after it.

## 4. Install

    python3 setup/echo_setup.py install --dry-run
    python3 setup/echo_setup.py install

The first command shows every file it would write. The installer never uses root, never replaces a file it did not write unless you add `--replace`,
and can be run again after every change to the settings. Keep this folder where it is afterwards: the services run from it.

It then prints a `docker compose` command. Run that one.

## 5. Home Assistant

Open `http://10.0.0.5:8123`, make an account, and

1. add the MQTT integration: broker `127.0.0.1`, port 1883, no user name;
2. make a long-lived access token (your profile, Security) and put it in `secrets.env`; run `install` again and
   `docker exec echo-assistant-nginx-1 nginx -s reload` (later, `install --start` does both);
3. set your home's place, so the weather is right. If your weather entity is not `weather.home`, put its name in the settings.

If you already run Home Assistant on this computer: this works with the container version that has its settings in `/config` and uses the host's network.
Other kinds cannot run the news and page commands as they are. Set `run_container = false` and `config_dir`, and add
`packages: !include_dir_named packages` below `homeassistant:` in its `configuration.yaml`, then restart it. The installer needs write access to that folder and says so if
it has none. The other containers use ports 1883, 1884, 8443, 10300 and 10400; stop anything of yours that already does.

## 6. The microphone program

    bash barge-in/spicap/build.sh
    adb connect 10.0.0.9:5555
    adb -s 10.0.0.9:5555 shell mkdir -p /data/local/tmp/echo-mic
    adb -s 10.0.0.9:5555 push barge-in/spicap/spicap /data/local/tmp/echo-mic/spicap
    adb -s 10.0.0.9:5555 push barge-in/spicap/spicap /data/local/tmp/echo-mic/spicap2
    adb -s 10.0.0.9:5555 shell chmod 755 /data/local/tmp/echo-mic/spicap /data/local/tmp/echo-mic/spicap2

The two names are the same program. Then start the services with the `systemctl` command that `install` printed, or:

    python3 setup/echo_setup.py install --start

`echo-adb` now also sets the Echo's firewall rules, so that only this computer can use its adb port.

## 7. WallPanel on the Echo

| Setting | Value |
|---|---|
| Dashboard URL | `http://10.0.0.5:8123/local/dashboard.html` |
| Start on boot, prevent sleep, full screen | on |
| Ignore SSL errors | on (the certificate was made by your own computer) |
| Camera | off |
| MQTT | on, version 5 |
| MQTT broker, port | `10.0.0.5`, `1884` |
| MQTT base topic | `wallpanel/mywallpanel/` |
| MQTT client id, discovery name | `echoshow5` |
| MQTT user name | `echoshow` |
| MQTT password | the text in `~/.config/echo-assistant/mqtt-echo.pass` |

Make WallPanel the home app when Android asks.

## 8. Check

    python3 setup/echo_setup.py doctor

Then say "Hey Jarvis, what time is it?"

## Optional parts

**Spotify.** Make an app at <https://developer.spotify.com/dashboard> with the redirect address `http://127.0.0.1:8793/callback`. Put
`SPOTIFY_CLIENT_ID=...` in `~/.config/spotify-host/app.env`, then run `python3 echo-listener/spotify_host.py auth` once.

**A model server of your own.** Instead of the `model` command: any server on this computer with an OpenAI-style interface and tool calling. Under
`[local_model]` set `enabled = true`, `server = "own"`, the port and the model's name.

**Claude.** Install Claude Code and sign in. Run `python3 tests/test_leak_real_cli.py` before you rely on it.

**Phone remote.** Needs Tailscale on the computer and the phone. Set `public_origin` and `allowed_users`, run `install --start`, then

    tailscale serve --bg --https=8443 http://127.0.0.1:5190
    python3 phone-remote/phone_remote.py init
    set -a; . ~/.config/echo-assistant/echo.env; set +a
    python3 phone-remote/phone_remote.py pair

and scan the code. It holds the remote's key, so do not share a picture of it.

**Paintings when idle.** `bash echo-ops/fetch-art.sh`

## Change, update, remove

After changing the settings: `python3 setup/echo_setup.py install --start`. It restarts the services and reloads the pages. It also says when Home
Assistant needs a restart. After changing `lan_ip` or the folders, run the `docker compose` command it prints as well.

### Update

    python3 setup/echo_setup.py update --check
    python3 setup/echo_setup.py update

The first command only says whether there is a newer release and where to read what is new. The second one gets it and does everything it needs: packages,
models, files, containers, restarting the services, and at the end the `doctor`. Your settings, passwords, notes, lists and Home Assistant's data stay
as they are. Jarvis does not answer for a minute or so meanwhile. Nothing updates by itself, and nothing looks for updates in the background.

- If it stops halfway, run it again: it goes on where it stopped.
- To go back: `python3 setup/echo_setup.py update --to v0.9.0`, with the version you had. 0.9.0 is the oldest one that can do this.
- It refuses when files in this folder were edited, and names them.
- If it says that the local model was not set up on this computer, run `model` and then `update` again.

**A folder without git**, such as an unpacked ZIP file, or a copy from before version 0.9.0: clone the released version into a new folder, as in step 1. In the new
folder run `venvs`, `models`, `install --start`, and the `docker compose` command it prints. It takes over your settings and data, because they are not in either
folder. Then delete the old folder. From then on, `update` works.

### Remove

    python3 setup/echo_setup.py uninstall --dry-run
    python3 setup/echo_setup.py uninstall
    docker compose -p echo-assistant down

Your settings, notes, models and Home Assistant's data stay. They are in `~/.config/echo-assistant`, `~/.local/state` and `~/.local/share`.
