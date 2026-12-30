# Echo assistant

Turn an old Echo Show 5 into your own voice assistant. A Linux computer in your home does the listening, the thinking and the talking; the Echo is its
microphone, speaker and screen. Your voice is turned into text on your computer and is not sent anywhere.

![Simulated demo. Nocti is asked whether an umbrella is needed tomorrow, saves a sticky note, and reads a recipe step and starts its timer.](docs/demo/demo.webp)

*A simulation, not a recording. The screens and the answers come from this project's own code; the weather, headlines, song and recipe are made up, and no real
Echo was used. It does not show how fast it answers. [How it was made](docs/demo/make_demo.py)*

## Will it work with what I have?

| You need | Details |
|---|---|
| **Echo Show 5, first generation (2019)** | Model **H23K37**. The number is on the Echo itself. The second and third generation share the name, but were not tried and need other software |
| **An Echo you can afford to lose** | You replace Amazon's software first, with [other people's tools](docs/echo.md). That erases the Echo, ends Alexa and the warranty, and **can ruin the device for good**. Not every one can be unlocked |
| **A 64-bit Intel or AMD computer that stays on** | About 4 GB of memory and 6 GB of disk to spare. No graphics card needed |
| **Ubuntu 26.04, Debian 13 or Arch Linux** | Others may work; nobody has tried |
| **One home network for both** | Ideally your router gives both a fixed address |

You should be at ease with a terminal. If you have all five, start with [docs/echo.md](docs/echo.md): it helps you find out whether your Echo can be unlocked
before you change anything.

**How far it is tested:** the original runs every day in one home. The installer is tested on all three systems with a simulated Echo. **As far as we know, nobody has yet
installed this package on a second computer with a second real Echo**, so you may be the first. [What was tested, and what was not](docs/how-it-works.md#what-was-tested)

## What it does

Its name is Nocti (say NOK-tee). Say "Okay Nocti", "Hey Nocti", "Listen, Nocti" or just "Nocti", then what you want. You can interrupt an answer, and ask a
follow-up without saying the name again.

The name is new, and [we trained its wake word ourselves](wake-training/README.md). So far it was tested with computer-made voices only: no person has tried it with a
real Echo yet. "Okay Nocti" was heard best. If it does not hear you well, [one setting](docs/options.md#the-wake-word) changes it to "Hey Jarvis", which has been used every day.

**Works after the installation:**

- "Set a pasta timer for nine minutes"
- "Remind me to call the plumber at five"
- "Add milk to the shopping list"
- "Leave a note, soup is in the fridge"
- "Do I need an umbrella tomorrow?"
- "Give me the news"
- "Turn on the kitchen light", and other Home Assistant commands

**Needs one more step:**

| To get | You need |
|---|---|
| Commands in your own words, not just fixed phrases | a [local model](docs/local-model.md) on your computer |
| Answers to general questions | the local model, or Claude |
| Recipes, read out step by step | Claude |
| Music on the Echo | Spotify Premium and a free developer app |
| Your calendar | a calendar in Home Assistant |
| Web search | your own SearXNG server |
| TV and camera | an Android TV, or a Reolink camera, in Home Assistant |
| A remote control page for your phone | Tailscale |

[How to switch these on](docs/options.md)

| Home | Sticky note | Recipe and timer |
|---|---|---|
| ![Simulated home screen: clock, weather, room temperatures, music and headlines](docs/demo/home.webp) | ![Simulated home screen with a sticky note in place of the headlines](docs/demo/note.webp) | ![Simulated recipe screen: one step, a running timer, and buttons](docs/demo/cooking.webp) |

*Simulated screens with made-up data.*

It is **not** a voice satellite for Home Assistant's own Assist. It uses Home Assistant to control your home, and does the listening itself.

## Set it up

1. **[Prepare the Echo](docs/echo.md).** Check that yours fits, unlock it, install LineageOS. This is the hard and risky part, and it belongs to other projects.
2. **[Install on the computer](docs/install.md).** Eight steps with commands to copy. The installer never uses root, shows what it will write, and does not replace files that
   it did not write unless you tell it to.
3. **Say "Okay Nocti, what time is it?"**

Stuck? [docs/troubleshooting.md](docs/troubleshooting.md), or open an [issue](https://github.com/jontyler21/echo-assistant/issues). To
[update](docs/install.md#update) or [remove](docs/install.md#remove) it later takes one or two commands. [CHANGELOG.md](CHANGELOG.md) says what is new.

## Privacy in short

- Sound is recognised on your computer. What you say is not kept unless you switch that on.
- The Echo cannot search your files. It reads and writes only its own notes, lists, timers and reminders.
- Weather, news, music, web search and recipes contact those services. With Claude on, the text of questions that Nocti cannot answer itself goes to Anthropic.
- Home Assistant is reachable from your whole network, as always, and LineageOS on the Echo has weaker protection than a phone. Do not put accounts you care about on it.

[All of it: what is stored, for how long, and which ports are open](docs/privacy.md)

## Licence

Copyright (c) 2026 jontyler21. **You can see the source, but this is not open source.** Under the [PolyForm Strict License 1.0.0](LICENSE), in short and without replacing its text:

- any noncommercial use is allowed: at home, for hobby projects, in schools and charities;
- commercial use is not;
- changing it, making new works from it, or distributing it is not. (GitHub's own terms let its users view and fork public repositories on GitHub; that gives no further rights.)

Installing it and setting it up need no changes to these files. Questions and problem reports are welcome as issues. Please do not send code changes: the licence does
not allow making them.

Parts made by others keep their own licences, which [THIRD_PARTY.md](THIRD_PARTY.md) lists; nothing here limits what those allow. The "Hey Jarvis" wake word model,
which you can choose instead of ours, comes from openWakeWord and is for noncommercial use only (CC BY-NC-SA 4.0). It is downloaded at setup either way, not included.

This project has nothing to do with Amazon, and none of the companies and projects named here endorse it. There is no warranty of any kind.
