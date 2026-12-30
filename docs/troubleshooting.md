# When something does not work

Start with `python3 setup/echo_setup.py doctor`. Each line that says FAIL names the part. Then look at that part's log:

    journalctl --user -u echo-listener -n 50
    docker logs --tail 50 echo-assistant-whisper-1

| What you see | Likely cause |
|---|---|
| "nothing was changed. These files exist ..." | you, or another program, wrote those files. Move them, or add `--replace` (a copy is kept) |
| "could not be downloaded" | the internet connection: run the same command again, it goes on where it stopped. If it says that a file "has been changed by its owner", get the newest version of this folder |
| "port ... is needed for ..., but another program uses it" | something else on this computer uses that port. The message has the command that shows what it is |
| "your user's service manager does not answer" | you came here with `su` or `sudo`. Log in as this user, directly or over ssh |
| "another echo_setup.py is already running" | the timer that follows the Echo, or another terminal. Wait a moment |
| "installed.json ... is damaged" | delete that file and run `install --replace`; your own files are kept as copies |
| "files are v... already, but not everything runs on them yet" | an update stopped halfway. The reason is above that line; run `update` again when it is solved, or go back with the command it names |
| "these files of the project were edited" | an update would overwrite them. The message has the command that puts the project's own files back |
| the Echo is not connected | the Echo is off, has a new address (set `mac`, and it is followed), or "ADB over network" was switched off. Run `adb connect` with its address and look at the Echo's screen for a question |
| the wake word does nothing | you say another one than `wake_word` in the settings: installations from before there was a choice answer to "Hey Jarvis", newer ones to "Nocti"; `spicap` is missing on the Echo; another app than WallPanel is in front (the microphone is paused then); or music is louder than the wake word |
| it hears "Nocti" only now and then | put "okay" in front, which was heard best in our tests. Or [go back to "Hey Jarvis"](options.md#the-wake-word) |
| after changing `wake_word`, neither name works | the wake word container still has the old model: run the `docker compose` command that `install` prints |
| it hears you but does not answer aloud | the voice service, WallPanel's MQTT password, or the Echo's volume |
| the page is there but buttons do nothing | "Ignore SSL errors" is off in WallPanel, or the Echo's address is not the one in the settings |
| weather or room temperature is empty | the token, or the entity names in the settings |
| nginx does not start | the computer does not have the address in `lan_ip`, or something else uses port 8443 |
| volume or screen brightness by voice fails | the Home Assistant app on the Echo is signed out, or its device name is not "Echo Show 5" |
| the local model is not used, or the first answers after a start come from fixed phrases | it reads its instructions first, up to a few minutes without a graphics card: `journalctl --user -u echo-model -n 30`. If it stays slow, `python3 setup/echo_setup.py model --test` shows how it does |
| it answers people who did not talk to it | it leaves most nearby talk alone, but not all. Say "never mind", lower `followup_seconds`, or set `conversation = false` |

Restarting the Echo is safe. The connection and the firewall rules come back by themselves within about a minute and a half.
