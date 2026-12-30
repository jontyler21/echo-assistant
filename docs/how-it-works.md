# How it works, and what was tested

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
| `wake-training/` | how the "Nocti" wake word was trained and tested |
| `phone-remote/`, `dog-camera/` | the optional phone page and camera |
| `docs/demo/` | the simulated pictures, and the program that makes them |

## What was tested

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
and `update` were tried on 2026-12-25 and 2026-12-27 in fresh containers on GitHub's two-core computers, with the same stand-in. Systems made from these three get
the same advice from the installer.

**Not tested at all:** the "Nocti" wake word with real people, a real Echo or a real television (the daily use above was with "Hey Jarvis"); a complete installation by somebody else on a second computer with a second Echo; any other Linux; the TV, camera and phone parts with other
people's devices. The unlocking steps belong to other projects and were not tested here.

## Running the tests

`bash run-tests.sh` runs every offline test in a sandbox without network. It needs bubblewrap, git, ImageMagick, and Python 3.13 or newer with numpy, Pillow,
aiohttp and PyYAML (Ubuntu and Debian: `python3-numpy python3-pil python3-aiohttp python3-yaml`). `tests/test_leak_real_cli.py` asks the real Claude program 28
times to read files it must not read; run it by hand after each Claude Code update.

`bash tests/install/run.sh ubuntu` (or `debian`, `arch`) installs everything on a clean system in a container, with a stand-in for the Echo. It speaks to it, restarts
it, updates it, gives the Echo a new address and uninstalls. GitHub does this for every change and once a week. Do not run it on the computer where your own
assistant lives. It does not replace a real Echo: the microphones, the speaker, the screen and WallPanel itself are only imitated.

`python3 tests/check_downloads.py` asks the real servers whether every file, container and package that the setup fetches is still there and unchanged.
