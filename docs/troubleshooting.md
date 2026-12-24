# When something does not work

Start with `python3 setup/echo_setup.py doctor`. Each line that says FAIL names the part. Then look at that part's log:

    journalctl --user -u echo-listener -n 50
    docker logs --tail 50 echo-assistant-whisper-1

| What you see | Likely cause |
|---|---|
| "nothing was changed. These files exist ..." | you, or another program, wrote those files. Move them, or add `--replace` (a copy is kept) |
| the Echo is not connected | the Echo is off, has a new address (set `mac`, and it is followed), or "ADB over network" was switched off. Run `adb connect` with its address and look at the Echo's screen for a question |
| "Hey Jarvis" does nothing | `spicap` is missing on the Echo; another app than WallPanel is in front (the microphone is paused then); or music is louder than the wake word |
| it hears you but does not answer aloud | the voice service, WallPanel's MQTT password, or the Echo's volume |
| the page is there but buttons do nothing | "Ignore SSL errors" is off in WallPanel, or the Echo's address is not the one in the settings |
| weather or room temperature is empty | the token, or the entity names in the settings |
| nginx does not start | the computer does not have the address in `lan_ip`, or something else uses port 8443 |
| volume or screen brightness by voice fails | the Home Assistant app on the Echo is signed out, or its device name is not "Echo Show 5" |
| it answers people who did not talk to it | it leaves most nearby talk alone, but not all. Say "never mind", lower `followup_seconds`, or set `conversation = false` |

Restarting the Echo is safe. The connection and the firewall rules come back by themselves within about a minute and a half.
