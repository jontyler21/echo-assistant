# Privacy

## What leaves your computer

- **Sound does not.** It is recognised on your computer.
- Weather, news, web search, recipes and Spotify contact those services. News videos load the player hls.js from cdnjs.cloudflare.com, checked against a
  fixed checksum.
- With Claude on, questions the assistant cannot answer itself go to Anthropic. Claude gets the text of your question only: no tools, no files, no memory.

## What the Echo can reach

- It has no way to search your files. It reads and writes its own sticky notes, lists, timers and reminders.
- `show_sessions`, off unless you turn it on, lets the Echo see the names of your running Claude Code sessions.

## What is kept, all of it on your computer

| What | How long |
|---|---|
| what you say | not kept, unless you set `keep_heard_text`. The service log says how many words there were, not which |
| notes, lists, timers, reminders, voice messages | until you remove them |
| a copy of the calendar, if you use one | the newest copy |
| recipes you asked for | 30 days |
| the last spoken reply, in one sound file | until the next one |
| camera clips, with the camera part on | up to 14 days |
| bark alerts, with the camera part on | the last 20 sound clips of ten seconds |
| how long each step of a request took, in numbers and fixed names, never your words | at most 4 MB, in `~/.local/state/echo-listener/timings.jsonl`. `python3 -I echo-listener/echo_timing.py` sums it up |

## What your network can reach

- The bridge and the pages on port 8443 answer only your computer and the Echo.
- **Home Assistant itself, on port 8123, is reachable from your whole network**, as always. Its `/local/` files need no login: the Echo's page files, the news, and the
  last spoken reply. A firewall rule that lets only the Echo and your own devices in to 8123 closes that ([install guide, step 1](install.md#1-programs-on-the-computer)).
- MQTT without a password is open to your computer only. The Echo has its own password and topics on port 1884.

## The Echo itself

LineageOS on the Echo runs without some of Android's protections and gives root access over adb. The firewall rules let only your computer use adb, but they
are set again after each restart, so there is a short gap. Do not put accounts you care about on the Echo.
