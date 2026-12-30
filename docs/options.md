# Settings and optional parts

Get the basic installation working first, then change one thing at a time. Apart from the wake word, everything here is off until you switch it on.

Settings are in `~/.config/echo-assistant/settings.toml`; the comments there explain each line. After changing them:

    python3 setup/echo_setup.py install --start

## The wake word

| `wake_word` under `[assistant]` | You say |
|---|---|
| `"nocti"`, in new installations | "Okay Nocti", "Hey Nocti", "Listen, Nocti", most other openings, or just "Nocti" (NOK-tee) |
| `"okay nocti"` | "Okay Nocti" only |
| `"hey jarvis"`, if the line is missing | "Hey Jarvis" |

The assistant calls itself by the name in it. After a change, run `install --start` and then the `docker compose` command that it prints: the container
needs the other model.

"Nocti" was tested with computer-made voices only. In a quiet room each was heard more than 90 times in 100. With some noise, "Okay Nocti" was heard 88 times in 100, "Hey
Jarvis" 83, and "Hey Nocti" and "Nocti" alone 62 and 66. Words that begin like it, such as "okay, knocking", sometimes wake it.
[All numbers](../wake-training/README.md)

## Parts to switch on

**Free speech.** `python3 setup/echo_setup.py model` finds a model that suits this computer: [local-model.md](local-model.md).

**Claude**, for recipes and for questions that nothing else can answer. Install Claude Code and sign in, then set `enabled = true` under `[claude]`. Run
`python3 tests/test_leak_real_cli.py` before you rely on it: it checks that Claude, asked from the Echo, cannot read your files. Recipes come from Claude and are not tested
ones. The [privacy page](privacy.md) says what is sent.

**Spotify.** Needs Spotify Premium and the Spotify app on the Echo. Make an app at <https://developer.spotify.com/dashboard> with the redirect address
`http://127.0.0.1:8793/callback`. Put `SPOTIFY_CLIENT_ID=...` in `~/.config/spotify-host/app.env`, then run `python3 echo-listener/spotify_host.py auth` once.

**Calendar.** Add your calendar to Home Assistant and put its name, such as `calendar.family`, in `calendar_entity`.

**Web search.** Run a [SearXNG](https://docs.searxng.org/) server and put its address in `searxng_url`.

**TV and camera.** Set up the TV with Home Assistant's "Android TV Remote" integration, and the camera with its own (made for Reolink). Then fill in `[tv]` or
`[dog_camera]`, and run `python3 setup/echo_setup.py venvs` before `install --start`: these parts can need more packages.

**Phone remote.** Needs Tailscale on the computer and the phone. Set `enabled`, `public_origin` and `allowed_users` under `[phone_remote]`, run `install --start`, then

    tailscale serve --bg --https=8443 http://127.0.0.1:5190
    python3 phone-remote/phone_remote.py init
    set -a; . ~/.config/echo-assistant/echo.env; set +a
    python3 phone-remote/phone_remote.py pair

and scan the code. It holds the remote's key, so do not share a picture of it.

**Paintings when idle.** `bash echo-ops/fetch-art.sh`
