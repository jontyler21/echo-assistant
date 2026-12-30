# Preparing the Echo Show 5

Four parts: **1** check that yours fits, **2** unlock it and install LineageOS, **3** set it up for this project, **4** put the apps on it. Parts 1 and 2 come before
the [install guide](install.md); that guide sends you back here for parts 3 and 4.

`10.0.0.9` in the commands is an example: use your Echo's own address.

**Read this first.** Replacing the Echo's software is unofficial and can go wrong.

- It can leave the Echo unusable for good. Only do it with one you can afford to lose.
- It ends the warranty, and may break Amazon's terms. Alexa is gone afterwards, and everything on the device is erased.
- The replacement is experimental. Its author says it runs with SELinux in permissive mode and asks you **not to store sensitive data on it**.
- This project did not make the unlock or the system, cannot support them, and does not include their files.

## 1. Check that yours fits

Nothing in this part changes the Echo. Stop here if one of these is not true:

- [ ] The model number on the Echo is **H23K37**.
- [ ] You know its bootloader, and the [table below](#can-yours-be-unlocked) and the newest posts say that it can be unlocked.
- [ ] You can afford to lose it.

Only the **Echo Show 5, first generation, 2019**, model **H23K37**, called "checkers". The microphone program and the screen layout were made for it. The second
generation (2021, "cronos") and the Echo Show 8 have their own unlocks and systems and have not been tried here. The package for the wrong model leaves the
Echo starting over and over.

Make sure before you touch anything:

- Read the model number on the Echo itself. "Echo Show 5" on the box or in an advertisement is not enough: three generations share the name.
- Find out which **bootloader** it has. This decides whether it can be unlocked at all. The [Kiosk Satellite notes][kiosk] explain how to read it without
  changing anything.
- Until you know, keep it off your Wi-Fi, so that it does not update by itself.

### Can yours be unlocked?

The bootloader's date is the best sign people have. The sources do not agree on everything:

| Bootloader | What is reported |
|---|---|
| 2024 (44072a3-20240709) | the best supported one: v2.0.2 has a program made for it, and several people succeeded. A few needed many attempts, or version 1.1.6 |
| 2022 (3c87b1c-20220128) | version 2.0.2 repeats the same step without end for many people. Two ways out are reported: version 1.1.6 of the unlock, or updating the Echo first |
| 2021 (5da77ac-20210918, e532665-20210306) | the same endless repeating. Reported ways out, by one person each: updating the Echo first, or opening the case |
| 2019 (cd178e6-20190703) | not over USB, say the Kiosk Satellite notes. In the thread it worked at least partly for one person; a complete unlock is not confirmed |

**Whether to update the Echo first is where the sources contradict each other, and the first post is out of date.**

- The first post (last changed 2026-11-03) says that Fire OS 6575.1, build 8848, closes the hole, and that you must not update.
- On **2026-11-19** the same author wrote in the thread that Amazon had undone this, and told people whose Echo could not be unlocked to update to 6575.1,
  build **8851**, and unlock then. Several people reported success after that, also with build 8892 in December.
- Nobody can promise that this is still so on the day you read it: the next update may close the hole again, and **there is no way back from an update**.

So: if yours can be unlocked as it is, do not update. If it cannot, look in the newest posts for the build that Amazon sends out now before you let it update.

## 2. Unlock and install LineageOS

**This project has not tested any of this, nor the table above.** Both are a summary, written on **2026-12-24**, of what the authors and the people in the threads say. The
threads change weekly, so where they differ from this page, believe the newest posts there.

The people who made this possible keep the only instructions you should follow. Read the whole first post and the newest pages of replies of each thread, and
download only from the links there:

1. Unlock and the recovery system (TWRP), by R0rt1z2, building on work by xyzz and k4y0z: [the unlock thread][unlock]. On that date the package was
   amonet-checkers-v2.0.2.
2. LineageOS 18.1 for checkers, by bengris32: [the LineageOS thread][lineage]. This assistant was used with the build of 2026-11-01, which was the
   newest on that date. The [release page](https://github.com/amazon-oss/releases/releases) gives a sha256 checksum for each build: compare it with your file.

[unlock]: https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-show-5-1st-gen-2019-checkers.4762900/
[lineage]: https://xdaforums.com/t/rom-unofficial-11-checkers-lineageos-18-1-for-the-amazon-echo-show-5-2019.4763475/
[kiosk]: https://github.com/jxlarrea/lineageos-echo-kiosk-satellite/blob/main/docs/unlocking.md

### Have ready

- A computer with Linux or Windows, and time without interruptions. (Somebody also made a macOS version, which is newer and less tried.)
- A Micro-USB cable that carries data, straight into the computer. One person's transfer kept stopping at about 45 % through a USB hub.
- The Echo's own power supply, and power that will not go out.
- Every file from both threads, downloaded before you begin.

### What happens, stage by stage

| Stage | Expect | Stop if |
|---|---|---|
| 1. Look | the Echo tells the computer what it is; nothing is changed | the model or the bootloader is not one the thread covers |
| 2. Unlock over USB | a tool on the computer works for up to about five minutes, after a pause of ten seconds in which you can still stop it | it repeats "sending" for more than ten minutes. That is not progress; see below |
| 3. Recovery system | the Echo starts into TWRP | it does not |
| 4. LineageOS | wiping, then installing. **This erases everything on the Echo** | TWRP shows an error: ask before you go on |
| 5. First start | Android's setup screen | it hangs on the moving logo, or starts over and over |

Another way to do stage 2 means opening the case and touching a point on the board while it starts, with a Linux computer. The first post keeps it for Echos that no longer
start, and expects it to work only on early ones, made in 2019 or not much later. It can do physical damage, and it is not for a first try.

### What goes wrong, and what people did

- **Unplugged or stopped while the unlock was being written.** The author says that this ruins the Echo for good, and most of these Echos have no lower way in for a repair.
  Once the tool says that the unlock most likely worked, leave everything alone for the full five minutes. It also says "Press any key to exit" at that point: **that does
  not mean it is finished.** One person pulled the plug there, and was lucky.
- **It keeps sending without end**, and the tool never says that it most likely worked. Some people stopped the tool at this point, after ten minutes to an hour, and report that
  the Echo still started normally. The author's warning about interrupting makes no such exception, so it stays a risk. The table above says what helped them.
- **Something was written to the bootloader (LK), preloader or TEE parts.** Never do that, by any method, the USB repair mode included. Install Amazon's original software only
  through TWRP, as the thread says.
- **It starts over and over, or stays on the Amazon logo**, after a newer LineageOS on an old unlock. People got out by updating the unlock to version 2 and TWRP to the newest.
- **It restarted by accident.** One person got back into TWRP by holding volume up while it started.
- **It still starts a little.** Version 2 of the unlock has a USB repair mode. The thread says how to use it.
- **Not solved on that date:** one Echo that hangs on the moving logo after build 8892, and one with a 2022 bootloader that forgets what was written to it.
- **It works, with faults.** People report thin black lines, flicker, and Wi-Fi trouble; the last has a
  [workaround](https://github.com/amazon-oss/releases/issues/27).

If you are not sure what you are looking at, leave the Echo as it is and ask in the thread before you try anything else.

### Afterwards

The LineageOS thread also links Amazon's original software, in case you want to go back. The mute button is also the power button now.

## 3. Settings on the Echo

You need `adb` on the computer for this: step 1 of the [install guide](install.md) installs it.

Use the touch screen, or [scrcpy](https://github.com/Genymobile/scrcpy) from your computer.

1. Join your Wi-Fi. Note the address and the Wi-Fi MAC address in Settings, About. Reserve that address in your router if you can.
2. Settings, About, tap "Build number" seven times. In Developer options turn on **USB debugging**, **ADB over network** and **Rooted debugging**.
3. On the computer, run each of these and accept the question on the Echo's screen ("always allow"):

       adb connect 10.0.0.9:5555
       adb -s 10.0.0.9:5555 root

4. Keep the screen in landscape:

       adb -s 10.0.0.9:5555 shell settings put system accelerometer_rotation 0
       adb -s 10.0.0.9:5555 shell settings put system user_rotation 0

Until step 6 of the install guide is done, anyone on your network can try to connect to the Echo's adb port. Do this on a network you trust.

## 4. The apps

Download these two on the computer, from their makers:

| App | For | File |
|---|---|---|
| [WallPanel 0.12.0](https://github.com/TheTimeWalker/wallpanel-android/releases/tag/v0.12.0) | shows the pages, plays the answers | `WallPanelApp-prod-universal-v0.12.0.apk` |
| [Home Assistant](https://github.com/home-assistant/android/releases/latest), "minimal" version | screen and volume by voice | `app-minimal-release.apk` |

and send them to the Echo, from the folder they are in:

    adb -s 10.0.0.9:5555 install WallPanelApp-prod-universal-v0.12.0.apk
    adb -s 10.0.0.9:5555 install app-minimal-release.apk

For music, also install Spotify, from an app store on the Echo.

That is all for now. Go on with [step 2 of the install guide](install.md#2-settings). Its step 7 has the settings for both apps.
