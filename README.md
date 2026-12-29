# Echo assistant

A voice assistant for an Echo Show 5 that no longer runs Amazon's software. A Linux computer in your home listens to the Echo's
microphones, understands what you say, does it, and answers through the Echo's speaker. The screen shows a clock, weather, news, music,
timers and recipes. Speech recognition and the voice run on your computer.

**You unlock the Echo first, with somebody else's project.** This repository does not contain the unlock and does not run it. [docs/echo.md](docs/echo.md)
says what to know beforehand and links to the people who made it. After that, the installer here sets up the computer's side, Home Assistant included.

**What you get** is an Echo that works with Home Assistant as a screen and as a device it can control, and that passes your spoken commands on to it. It is
**not** a voice satellite of Home Assistant's own Assist: it does not appear there as one, and the listening is done by this project's own program.

## Read this before you start

- **It can ruin the Echo.** Replacing Amazon's software is unofficial. It can leave the device unusable for good, it ends the warranty, it erases
  everything on it, and it may break Amazon's terms. [docs/echo.md](docs/echo.md) says more. Only use an Echo you can afford to lose.
- **It has been tested in one home only.** It is made from a system that runs there every day.
  - Tried in an isolated test setup with a stand-in for the Echo and computer-made speech: installing, updating to a new version and back, restarting, a changed Echo address,
    uninstalling, and spoken commands for timers, lists and notes.
  - **Not tried:** a complete installation by somebody else on a second computer with a second Echo, any Linux not in the table under
    [Tested on](#tested-on), and the TV, camera and phone parts with other people's devices. The unlocking steps belong to other projects and were not tested here.
- **Source-available, noncommercial, no modifications.** You may read it and use it at home as it is. You may not use it commercially, change it, or pass it
  on. The terms are the [PolyForm Strict License 1.0.0](LICENSE); see [Licence](#licence) below.
- **The "Hey Jarvis" wake word model is for non-commercial use only** (CC BY-NC-SA 4.0, from openWakeWord). It is downloaded at setup, not included. See
  [THIRD_PARTY.md](THIRD_PARTY.md). Experimental models of our own, made without non-commercial material, can be switched on instead, for "Hey Jarvis" and for
  another name, "Nocti", with or without a "hey", "okay" or "listen" in front: see [wake-training](wake-training/README.md).
- This project has nothing to do with Amazon, and none of the companies and projects named here endorse it. There is no warranty of any kind.

## What it does

| Always | When you switch it on |
|---|---|
| "Hey Jarvis", follow-up questions, interrupting a reply | understanding free speech with a model on your computer; questions answered by it, or by Claude |
| timers, reminders, lists, sticky notes | calendar, web search |
| weather, news, recipes with steps on the screen | an Android TV |
| Spotify on the Echo | a camera with clips, alerts and privacy mode |
| Home Assistant commands | a remote control page for your phone |

## What you need

- An Echo Show 5 **first generation (2019, "checkers")** with LineageOS 18.1. See [docs/echo.md](docs/echo.md) first: it explains what can go wrong.
- An x86-64 Linux computer that is always on, with systemd, Docker, and about 4 GB of memory and 6 GB of disk to spare. No graphics card is needed.
  - A local model that understands free speech is optional. The smallest one takes about 3 GB more memory and 3 GB more disk, so a computer with 8 GB of memory can
    be enough; the setup tests on your computer whether it is fast and accurate enough. Without one, Jarvis understands fixed phrases.
- Both on the same network, with fixed addresses if your router allows it.

### Tested on

| | Ubuntu 26.04.1 LTS | Debian 13.8 | Arch Linux (December 2026) |
|---|---|---|---|
| The installer from `init` to `doctor`, restart of the computer, uninstall, installing again | yes | yes | yes |
| `update` to a newer version and back again, with settings and notes kept | yes | yes | yes |
| Spoken commands (time, timer, list), the voice, Home Assistant commands | yes | yes | yes |
| Offline tests | yes | yes | yes |
| The local model that the installer sets up: chosen, tested, started and asked by voice | yes, without a graphics card | yes, without a graphics card | yes, without a graphics card |
| A real Echo with its apps, MQTT set up inside Home Assistant (install guide, step 5), a real network, daily use | **no** | **no** | on one Arch-based computer |
| Phone page, camera, TV, Claude, a model server of your own | **no** | **no** | on one Arch-based computer |

"Yes" means: on 2026-12-24, in a new virtual machine made from the official image, with a stand-in for the Echo and computer-made speech. The local model
and `update` were tried on 2026-12-25 and 2026-12-27 in fresh containers on GitHub's two-core computers, with the same stand-in. Other Linux systems
and other versions may work; nobody has tried. Systems made from these three get the same advice from the installer.

## Set it up

Follow [docs/install.md](docs/install.md). In short:

    git clone https://github.com/jontyler21/echo-assistant && cd echo-assistant
    python3 setup/echo_setup.py init       # then fill in ~/.config/echo-assistant/settings.toml and secrets.env
    python3 setup/echo_setup.py check
    python3 setup/echo_setup.py venvs
    python3 setup/echo_setup.py models
    python3 setup/echo_setup.py model      # optional: a local model that suits this computer
    python3 setup/echo_setup.py install --dry-run
    python3 setup/echo_setup.py install
    python3 setup/echo_setup.py doctor

Later, `python3 setup/echo_setup.py update` gets the newest [release](https://github.com/jontyler21/echo-assistant/releases) and keeps your settings and data.
[CHANGELOG.md](CHANGELOG.md) says what changed.

If something does not work: [docs/troubleshooting.md](docs/troubleshooting.md).

## How it fits together

    Echo Show 5                          your computer
    microphones  --- adb over Wi-Fi ---> echo-listener --> wake word, speech to text (containers)
                                             |
                                             +--> own skills: timers, notes, weather, music, TV ...
                                             +--> Home Assistant
                                             +--> local model or Claude, only if switched on
                                             v
    speaker, screen <--- MQTT, web ----- echo-tts (voice), echo-bridge and nginx (pages)

| Folder | What is in it |
|---|---|
| `setup/` | the installer, service and container templates, package locks |
| `config/` | example settings |
| `echo-listener/` | the assistant itself, one file per skill, with its tests |
| `ha-scripts/` | the bridge behind the Echo's pages, news |
| `web/` | the Echo's pages |
| `tts-lab/` | the voice server |
| `barge-in/` | echo cancelling, and `spicap`, the small program that reads the microphones on the Echo |
| `echo-adb/`, `lan-hardening/` | the connection to the Echo and its firewall rules |
| `echo-ops/` | health alerts, screen brightness, paintings for the idle page, wake word patch |
| `wake-training/` | how our own wake word models are trained and tested; not needed to use the assistant |
| `phone-remote/`, `dog-camera/` | the optional phone page and camera |

## Privacy

- Sound is recognised on your computer. It is not sent anywhere.
- The Echo has no way to search your files. It reads and writes its own sticky notes, lists, timers and reminders. Claude, if you
  switch it on, gets the text of your question only: no tools, no files, no memory. `show_sessions`, off unless you turn it on,
  lets the Echo see the names of your running Claude Code sessions.
- With Claude on, questions the assistant cannot answer itself go to Anthropic. Weather, news, web search, recipes and Spotify contact those services. News
  videos load the player hls.js from cdnjs.cloudflare.com, checked against a fixed checksum.
- What you say is not kept, unless you set `keep_heard_text`. The service log is written to say how many words there were, not which.
- Kept on your computer, because the features need it: notes, lists, timers, reminders and voice messages until you remove them; a copy of the calendar,
  if you use one; recipes you asked for, for 30 days; and the last spoken reply, in one sound file, until the next one. With the camera part on, camera clips
  stay for up to 14 days, and bark alerts keep the last 20 ten-second sound clips.
- Also kept: how long each step of a request took and which part answered, in numbers and fixed names, never your words
  (`~/.local/state/echo-listener/timings.jsonl`, at most 4 MB). `python3 -I echo-listener/echo_timing.py` sums it up.
- The bridge and the pages on port 8443 answer only your computer and the Echo. **Home Assistant itself, on port 8123, is reachable from your whole
  network**, as always. Its `/local/` files need no login: the Echo's page files, the news, and the last spoken reply. A firewall rule that lets only the
  Echo and your own devices in to 8123 closes that (docs/install.md, step 1). MQTT is open to your computer only; the Echo has its own password and topics.
- LineageOS on the Echo runs without some of Android's protections and gives root access over adb. The firewall rules let only your computer use
  adb, but they are set again after each restart, so there is a short gap. Do not put accounts you care about on the Echo.

## Tests

`bash run-tests.sh` runs every offline test in a sandbox without network. It needs bubblewrap, git, ImageMagick, and Python 3.13 or newer with numpy, Pillow,
aiohttp and PyYAML (Ubuntu and Debian: `python3-numpy python3-pil python3-aiohttp python3-yaml`). `tests/test_leak_real_cli.py` asks the real Claude program 28 times to read files it must not read; run it by hand after each Claude Code update.

`bash tests/install/run.sh ubuntu` (or `debian`, `arch`) installs everything on a clean system in a container, with a stand-in for the Echo. It speaks to it, restarts
it, updates it, gives the Echo a new address and uninstalls. GitHub does this for every change and once a week. Do not run it on the computer where your own assistant lives. It
does not replace a real Echo: the microphones, the speaker, the screen and WallPanel itself are only imitated.

`python3 tests/check_downloads.py` asks the real servers whether every file, container and package that the setup fetches is still there and unchanged.

## Licence

Copyright (c) 2026 jontyler21. Licensed under the [PolyForm Strict License 1.0.0](LICENSE). In short, and without replacing its text:

- any noncommercial use is allowed: personal use, hobby projects, schools, charities;
- commercial use is not;
- changing it, making new works from it, or distributing it is not. (GitHub's own terms let its users view and fork public repositories on GitHub; that gives no
  further rights.)

Installing it and setting it up need no changes to these files. Your settings, passwords, services and data all go into your own folders outside this one:
`~/.config`, `~/.local` and the Home Assistant folder you name. Questions and problem reports are welcome as issues. Please do not send code changes: the
licence does not allow making them.

This licence covers only this project's own work. The parts made by others keep their own licences, which [THIRD_PARTY.md](THIRD_PARTY.md) lists with their
texts in `licenses/`; nothing here limits what those licences allow you to do with those parts.
