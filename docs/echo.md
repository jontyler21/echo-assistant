# Preparing the Echo Show 5

**Read this first.** Replacing the Echo's software is unofficial and can go wrong.

- It can leave the Echo unusable for good. Only do it with one you can afford to lose.
- It ends the warranty, and may break Amazon's terms. Alexa is gone afterwards, and everything on the device is erased.
- The replacement is experimental. Its author says it runs with SELinux in permissive mode and asks you **not to store sensitive data on it**.
- This project did not make the unlock or the system, cannot support them, and does not include their files.

## Which Echo

Only the **Echo Show 5, first generation, 2019**, called "checkers". The microphone program and the screen layout were made for it. The second generation
(2021, "cronos") and the Echo Show 8 have their own systems and have not been tried here. Check the model before you buy or start.

## Unlock and install

The people who made this possible keep the only instructions you should follow, because steps and versions change. Read the whole first post and the
newest replies of each thread, and download only from the links there.

1. Unlock and install the recovery system (TWRP), by R0rt1z2, building on work by xyzz and k4y0z:
   <https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-show-5-1st-gen-2019-checkers.4762900/>
2. Install LineageOS 18.1 for checkers, by bengris32:
   <https://xdaforums.com/t/rom-unofficial-11-checkers-lineageos-18-1-for-the-amazon-echo-show-5-2019.4763475/>

The second thread also links Amazon's original software, in case you want to go back. This assistant was used with the build of 2026-11-01.
The mute button is also the power button now.

## Settings on the Echo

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

## Apps

| App | For | From |
|---|---|---|
| WallPanel 0.12.0 | shows the pages, plays the replies | <https://github.com/TheTimeWalker/wallpanel-android/releases> |
| Home Assistant, "minimal" version | screen and volume by voice | <https://github.com/home-assistant/android/releases> |
| Spotify | music on the Echo (optional) | an app store on the Echo |

In the Home Assistant app, sign in and set the device name to **Echo Show 5**: the names `notify.mobile_app_echo_show_5` and
`sensor.echo_show_5_volume_level_music` come from it. Turn on the "Volume level music" sensor. It can only be done once Home Assistant runs (install
guide, step 5).

WallPanel is set up in step 7 of the install guide.
