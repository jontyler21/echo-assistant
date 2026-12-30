# Installing on the computer

Eight steps, in this order. Steps 1 to 5 set up the computer, 6 and 7 the Echo, and step 8 checks everything. You can stop after any step and go on later, and every
`echo_setup.py` command can be run again.

**Before you start**, the Echo has LineageOS 18.1 on it: [echo.md, parts 1 and 2](echo.md).

The addresses here are examples. Wherever you see them, use your own:

| Example | Is |
|---|---|
| `10.0.0.5` | the computer (`hostname -I` shows it) |
| `10.0.0.9` | the Echo (in its Settings, About) |

Give both a fixed address in your router if you can.

## 1. Programs on the computer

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

**On all of them**, let your user use Docker, let the services start without you logging in, and restart the computer:

    sudo usermod -aG docker "$USER"
    sudo loginctl enable-linger "$USER"
    sudo reboot

The restart matters: signing out and in again is not enough for the services. Being in the `docker` group is as good as being root on this computer.

**If you use a firewall**, let the Echo in. For Ubuntu's `ufw`, with the Echo's own address:

    sudo ufw allow from 10.0.0.9 to any port 8123,8443 proto tcp

Do the same for port 8123 from each device you use Home Assistant from. **If you have none, turn one on** (if you reach this computer over ssh, allow that first, or you lock yourself out). Without a firewall, everybody on your network can reach Home
Assistant's login page and the files of the Echo's pages, the last spoken reply included.

<details><summary>More about firewalls, uv and Docker</summary>

- The Echo uses TCP ports 8123, 8443 and 1884. `ufw` is off until you turn it on, and Debian comes without a firewall. `ufw` has no say over 1884, because
  [Docker opens its published ports past it](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw). That port wants the password from step 7.
- Ubuntu and Debian have no `uv` package; `pipx` gets it from its makers on PyPI, for your user only. `uv` later downloads its own Python 3.14 if your system has another
  one. Your system's Python stays as it is; it has to be 3.11 or newer.
- Docker's own packages from docker.com, its snap version and its rootless mode were not tried.

</details>

**Get this project**, into a folder without spaces in its path:

    git clone https://github.com/jontyler21/echo-assistant
    cd echo-assistant

Keep that folder: the services run from it, and updates arrive in it. Run all commands of this guide there.

**Now connect to the Echo:** do [parts 3 and 4 of echo.md](echo.md#3-settings-on-the-echo), then come back.

## 2. Settings

    python3 setup/echo_setup.py init

This makes two files in `~/.config/echo-assistant`:

- **`settings.toml`**: fill in `lan_ip` (the computer) and `ip` (the Echo), and your `timezone`. Leave every optional part off for now.
- **`secrets.env`**: `HA_TOKEN` is a Home Assistant token. You get it in step 5. Until then put any 20 or more letters there.

Then

    python3 setup/echo_setup.py check

**You should see:** `The settings are complete, and this computer is ready.` Otherwise it lists each problem and, for missing programs, the command to install them.

## 3. Packages and models

    python3 setup/echo_setup.py venvs
    python3 setup/echo_setup.py models

This downloads about 1 GB, and checks every file. If the connection is cut or you press Ctrl-C, run the same command again.

**Optional, now or later:** a [local model](local-model.md), so that the assistant understands your own words and not only fixed phrases. It needs about 8 GB of memory in all,
and the command tests whether your computer is fast enough:

    python3 setup/echo_setup.py model

## 4. Install

    python3 setup/echo_setup.py install --dry-run
    python3 setup/echo_setup.py install

The first command only shows the files it would write. The second one writes them and ends with `Written. What is left:` and a list.

**Run the `docker compose` command from that list now.** Leave the `systemctl` command for step 6.

The installer never uses root, and never replaces a file it did not write unless you add `--replace`.

## 5. Home Assistant

Open `http://10.0.0.5:8123` and make an account. Then:

1. Set your home's place, so that the weather is right.
2. Add the **MQTT** integration: broker `127.0.0.1`, port `1883`, no user name.
3. Make a **long-lived access token** (your profile, Security) and put it in `secrets.env` in place of the letters from step 2.
4. Run

       python3 setup/echo_setup.py install
       docker exec echo-assistant-nginx-1 nginx -s reload

If your weather entity is not `weather.home`, put its name in the settings before that.

<details><summary>If you already run Home Assistant on this computer</summary>

This works with the container version that has its settings in `/config` and uses the host's network. Other kinds cannot run the news and page commands as they are. Before step 4, set
`run_container = false` and `config_dir`, and add `packages: !include_dir_named packages` below `homeassistant:` in its `configuration.yaml`, then restart it. The installer
needs write access to that folder and says so if it has none. The other containers use ports 1883, 1884, 8443, 10300 and 10400; stop anything of yours that
already does.

</details>

## 6. The microphone program

This builds the small program that reads the Echo's microphones, and copies it there:

    bash barge-in/spicap/build.sh
    adb connect 10.0.0.9:5555
    adb -s 10.0.0.9:5555 shell mkdir -p /data/local/tmp/echo-mic
    adb -s 10.0.0.9:5555 push barge-in/spicap/spicap /data/local/tmp/echo-mic/spicap
    adb -s 10.0.0.9:5555 push barge-in/spicap/spicap /data/local/tmp/echo-mic/spicap2
    adb -s 10.0.0.9:5555 shell chmod 755 /data/local/tmp/echo-mic/spicap /data/local/tmp/echo-mic/spicap2

(The two names are the same program.) Now start the services:

    python3 setup/echo_setup.py install --start

From now on the Echo's firewall lets only this computer use its adb port.

## 7. The apps on the Echo

**Home Assistant app.** Open it, connect to `http://10.0.0.5:8123` and sign in. Set the device name to exactly **Echo Show 5**, and turn on the
"Volume level music" sensor. Volume and screen brightness by voice depend on both.

**WallPanel.** This shows the pages and plays the answers. In its settings:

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

**You should see** a list of lines that start with `ok`, and `ALL PASS` at the end. Then say:

> Okay Nocti, what time is it?

Something says `FAIL`, or it stays quiet? See [troubleshooting.md](troubleshooting.md). You say it NOK-tee; "Hey Nocti", "Listen, Nocti" and just "Nocti" work too, and
[another setting](options.md#the-wake-word) brings back "Hey Jarvis".

**Next:** switch on Spotify, recipes, a calendar and more in [options.md](options.md).

## Change, update, remove

After changing the settings: `python3 setup/echo_setup.py install --start`. It restarts the services and reloads the pages. It also says when Home
Assistant needs a restart. After changing `lan_ip`, the wake word or the folders, run the `docker compose` command it prints as well.

### Update

    python3 setup/echo_setup.py update --check
    python3 setup/echo_setup.py update

The first command only says whether there is a newer release and where to read what is new. The second one gets it and does everything it needs: packages,
models, files, containers, restarting the services, and at the end the `doctor`. Your settings, passwords, notes, lists and Home Assistant's data stay
as they are. The assistant does not answer for a minute or so meanwhile. Nothing updates by itself, and nothing looks for updates in the background.

- If it stops halfway, run it again: it goes on where it stopped.
- To go back: `python3 setup/echo_setup.py update --to v0.9.0`, with the version you had. 0.9.0 is the oldest one that can do this.
- It does not change what you say to wake it. If you installed when "Hey Jarvis" was the only wake word, that stays, and the update tells you how to
  [change to "Nocti"](options.md#the-wake-word).
- A version from before there was a choice does not know the setting `wake_word`. To go back to one, first remove the lines `wake_word` and `wake_model` from
  `settings.toml`; it listens for "Hey Jarvis".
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
