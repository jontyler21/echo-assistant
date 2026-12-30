# Changes

To update: `python3 setup/echo_setup.py update` (see [docs/install.md](docs/install.md)).

## 0.9.0

The first release. It is not called 1.0 yet because, as far as we know, nobody has installed it on a second computer with a second Echo.

**What it is.** A voice assistant for an Echo Show 5 (first generation) that no longer runs Amazon's software. A Linux computer at home does the listening and
the talking. Timers, reminders, lists, sticky notes, weather, news and Home Assistant commands work without a model. Free speech, recipes (from Claude), Spotify,
a TV, a camera and a phone page can be switched on.

**New since the first published copy**

- New installations have a name of their own: Nocti (NOK-tee). Say "Okay Nocti", "Hey Nocti", "Listen, Nocti" or just "Nocti". We trained the wake word
  ourselves, and it was tested with computer-made voices only. **If you already installed it, nothing changes: you keep "Hey Jarvis"**, and `update` tells
  you how to change. `wake_word` in the settings [chooses](docs/options.md#the-wake-word).
- `echo_setup.py update` gets the newest release and keeps your settings, passwords, notes and data. `update --check` only looks, `update --to` goes back.
- The installer recovers from cut connections, a full disk, broken packages and being stopped halfway, and names busy ports before it changes anything.
- Ubuntu 26.04 and Debian 13 work as well as Arch Linux.
- `echo_setup.py model` picks a local model that suits the computer, tests it there, and switches it on only if it is fast and accurate enough.
- With a local model, the assistant stays quiet far more often when people nearby talk to each other. Measured on 970 typed example lines that were not used to build it:
  Gemma 4 E2B, the model for most computers, reacted to 34 of 320 remarks instead of 128, and missed 29 of 650 requests instead of 36. Nemotron 3.5 Bolt E4B, for
  computers with a graphics card, reacted to 77 instead of 137, and missed 8 instead of 7. It still answers some talk that was not meant for it.
- A command said in one breath with "Hey Jarvis" is no longer cut off at the front.
- Speech recognition stays in memory, so the first command after quiet hours does not wait for the disk. A log of numbers, never words, shows what takes long.
- The local services answer only programs on the host and the pages of the assistant, not other websites that are open in a browser there.
- aiohttp 3.14.4, which fixes known vulnerabilities.

**Tested** with every change, on fresh Ubuntu, Debian and Arch systems, with a stand-in for the Echo and computer-made speech: installing, spoken commands, updating
and going back, restarting, a changed Echo address, uninstalling.

**Not tested**

- A complete installation on a second computer with a real second Echo. The original runs every day in one home.
- The "Nocti" wake word with real people and a real Echo. The original listens for "Hey Jarvis".
- Staying quiet during real talk: no real voices, microphone or Echo were used to measure it.
- AMD and Intel graphics cards. The local model was tried on one NVIDIA card and on processors alone.
- The TV, camera and phone parts with anybody else's devices.

**Know before you start**

- Unlocking the Echo is somebody else's project and can ruin the device. Read [docs/echo.md](docs/echo.md) first.
- The licence is the [PolyForm Strict License 1.0.0](LICENSE): noncommercial use as it is; no changes, no passing on. The "Hey Jarvis" wake word model is for
  noncommercial use only, too.
