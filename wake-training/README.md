# Our own wake word models

The assistant normally listens with the `hey_jarvis` model of [openWakeWord](https://github.com/dscripka/openWakeWord), which may not be used
commercially (CC BY-NC-SA 4.0). This folder trains others from material without that limit. The results are in `echo-ops/containers/wake-model/own/`:

| Say | Model |
|---|---|
| "Hey Jarvis" | `hey_jarvis.tflite` |
| "Okay Nocti" (NOK-tee) | `okay_nocti.tflite` |
| "Nocti", alone or behind any opening: "Hey Nocti", "Listen, Nocti", "Good morning, Nocti" | `nocti.tflite` |

**They are experimental and switched off.** They were tested with synthetic voices and in simulated rooms, "Hey Jarvis" also with recordings of real people
saying "Jarvis". No person has tried them in front of an Echo.

## Try one

1. In `~/.config/echo-assistant/settings.toml`, under `[assistant]`, set `wake_word = "nocti"`, or `"okay nocti"` to have it answer to that phrase
   only. For our own model of "Hey Jarvis", set `wake_model = "own"` instead.
2. Run `python3 setup/echo_setup.py install`, then the "containers" command it prints.
3. Say it from the places you normally use, with the television on and off. To go back, set `wake_word = "hey jarvis"` and `wake_model = "builtin"`, and repeat step 2.

With another wake word the assistant also calls itself Nocti.

## "Okay Nocti" and "Nocti" compared with "Hey Jarvis"

The assistant checks each wake: it writes down the last 1.6 seconds with its speech recognition, and goes on only if that looks like the wake word.
`evaluate_whole.py` tests the two steps together. The voices (Kokoro), rooms, noise and recordings were not used in training. `results_whole.json` has all numbers.

Each cell is what the model alone gives / what is left after the check.

| You say | Setting | Quiet | Some noise | Noisy room |
|---|---|---|---|---|
| "Hey Jarvis" | current model | 99 / 98 % | 93 / 83 % | 63 / 41 % |
| "Hey Jarvis" | our model | 99 / 98 % | 93 / 79 % | 75 / 49 % |
| "Okay Nocti" | `okay nocti` | 100 / 100 % | 96 / 86 % | 80 / 65 % |
| "Okay Nocti" | `nocti` | 100 / 100 % | 97 / 88 % | 71 / 62 % |
| "Listen Nocti" | `nocti` | 100 / 100 % | 100 / 86 % | 75 / 52 % |
| "Hello Nocti" | `nocti` | 100 / 100 % | 95 / 89 % | 71 / 48 % |
| "Alright Nocti" | `nocti` | 100 / 98 % | 98 / 86 % | 73 / 54 % |
| "Excuse me Nocti" | `nocti` | 100 / 98 % | 89 / 84 % | 68 / 48 % |
| "Good morning Nocti" | `nocti` | 100 / 95 % | 93 / 79 % | 77 / 62 % |
| "Wake up Nocti" | `nocti` | 100 / 98 % | 80 / 68 % | 55 / 46 % |
| "Hi Nocti" | `nocti` | 100 / 96 % | 91 / 70 % | 73 / 38 % |
| "Hey Nocti" | `nocti` | 98 / 98 % | 93 / 62 % | 73 / 39 % |
| "Yo Nocti" | `nocti` | 100 / 100 % | 96 / 64 % | 64 / 27 % |
| "Oh Nocti" | `nocti` | 100 / 73 % | 93 / 30 % | 64 / 14 % |
| "Nocti" | `nocti` | 95 / 92 % | 85 / 66 % | 59 / 41 % |

| ... and a command in the same breath | Setting | Quiet | Some noise | Noisy room |
|---|---|---|---|---|
| "Hey Jarvis" | current model | 100 / 96 % | 93 / 75 % | 79 / 50 % |
| "Okay Nocti" | `okay nocti` | 100 / 100 % | 100 / 100 % | 82 / 75 % |
| "Okay Nocti" | `nocti` | 100 / 100 % | 96 / 96 % | 71 / 68 % |
| "Nocti" | `nocti` | 86 / 79 % | 71 / 54 % | 39 / 29 % |

Woken by mistake in 15.7 hours of speech, music and noise: "Hey Jarvis" 16 / 0 (current model) and 19 / 1 (ours), `okay nocti` 13 / 0, `nocti` 38 / 1.

- **`nocti` takes the name with whatever is said in front of it**: it learned twenty openings and the name alone. "Wake up" and "oh" were kept out of training, to see
  what an unknown opening does: the model hears them, but "oh, not ..." and "oh no" are too common in ordinary talk for the check to accept.
- **An opening helps, "okay" most.** Alone, or behind a short "hey", "hi" or "yo", speech recognition more often writes something that no longer looks like the name.
- **Its weak side: words that begin like "Nocti"**, most of all behind "okay": "okay, knocking", "okay, not easy". Of phrases that training did not contain, these still
  pass the check: behind "okay" 10 to 27 % (setting `okay nocti`: 16 to 27 %), behind other openings 4 to 12 %, alone 0 to 5 %.
- `nocti` was trained to be more sensitive than the others (`--per-hour 2`), because the check stops nearly all of its false wakes. Without the check it would wake
  by mistake about four times an hour with a television on. If speech recognition does not answer, the assistant goes on without the check.
- What counts as "Nocti" in a transcript is in `echo-listener/echo_wakename.py`. The list began with 120 clips of the training voices, and was widened twice after looking at what
  speech recognition wrote for the test voices. So the numbers after the check are somewhat too good; those of the models alone are not affected.
- The false wakes are too few to rank the wake words. Real television, conversation and people were not tested.

## "Hey Jarvis": our model and the current one

The models alone, without the check, at the assistant's threshold (0.5), on voices, rooms, noise and recordings that were not used in training. `results.json` has all numbers.

| It should wake | current | own |
|---|---|---|
| Synthetic "hey" + real person's "Jarvis", quiet (380 clips) | 93.4% | 93.7% |
| the same, in a room with some noise | 83.2% | 90.0% |
| the same, in a noisy room | 52.1% | 72.9% |
| Kokoro voices, quiet (164 clips) | 98.8% | 98.8% |
| the same, in a room with some noise | 92.7% | 92.7% |
| the same, in a noisy room | 63.4% | 75.0% |

| It should stay quiet | current | own |
|---|---|---|
| People reading English, 6.7 hours | 3 wakes | 6 wakes |
| The same speech over music, like a television, 6.7 hours | 13 wakes | 13 wakes |
| Single words, 2 hours | 0 | 0 |
| Similar phrases such as "hey Travis", quiet (162 clips) | 8.6% | 3.1% |
| "Jarvis" without the "hey", quiet (380 clips) | 58.2% | 38.2% |

- The counts of false wakes are too small to tell the two models apart. Music and noise alone woke neither, but those tests were short (20 minutes).
- The assistant checks each wake with speech recognition as well, so fewer of these false wakes would get through.
- The test speech is people reading sentences aloud (FLEURS). It includes recordings whose speakers may also be in the training part, because FLEURS does not
  say who is speaking; no sentence is in both. Real television and real conversation were not tested.
- Our model's scores lie closer to 0.5 than the other's. Raising the threshold would make it miss far more.
- In the assistant's own container it loads, reports its scores, and reacts at the same moment as the current model (median difference 0 ms).

## Licences

`sources.json` lists every recording and voice with its licence, address, maker and checksum; `sources.py` refuses anything outside a short list of licences that
allow commercial use. Checked at the sources on 2026-12-27.

| Part | Licence |
|---|---|
| Voices: Piper `en-us-libritts-high` by Michael Hansen, trained from scratch on [LibriTTS](https://www.openslr.org/60/) (H. Zen and others) | CC BY 4.0 (the data) |
| Speech: [FLEURS](https://huggingface.co/datasets/google/fleurs) (A. Conneau and others), English, Spanish, German, French | CC BY 4.0 |
| Words and household noise: [Speech Commands](https://arxiv.org/abs/1804.03209) (P. Warden) | CC BY 4.0 |
| Music, put together from notes of [NSynth](https://magenta.tensorflow.org/datasets/nsynth) (J. Engel and others) | CC BY 4.0 |
| Room echoes, fans and hum | computed here |
| `embedding_model`, which turns sound into numbers; [Google's speech embedding](https://arxiv.org/abs/2002.01322), converted by openWakeWord | Apache 2.0 |

These recordings and voices were changed (cut, mixed, echoed) for training. Their makers do not endorse this project.

- **The usual recipe is not clean.** It uses Piper's `libritts_r medium` voice, which was fine-tuned from `lessac`, whose recordings are licensed for research.
  Many other Piper voices descend from `lessac` or from `ryan` (CC BY-NC-SA), so they were left out. The current openWakeWord model was not used to label or
  filter anything either.
- **One loose end.** openWakeWord's README gives Google's model as Apache 2.0, and also says that the models it includes are non-commercial. We read the second
  as meaning its wake words. Ask its author before selling anything that contains these files.
- The wake word container still contains openWakeWord's own models, used or not. A product would need an image without them.
- "Nocti" as a product name: NOCTI is an American organisation for career exams, and there is a small Android app of that name. No voice assistant was found.
- "Jarvis" as a product name is a separate question: Marvel has [opposed a trademark](https://www.goodmans.ca/insights/post/goodmans-ip-blog/marvel-and-nimbix-oppose-blackberry-jarvis-trademark)
  on it before. This is not legal advice.
- The model itself is under this repository's [licence](../LICENSE).

## Train it again

It needs Linux, Python 3.12, 4 processor cores, 16 GB of memory, 60 GB of disk and about three hours for a phrase. No graphics card.

```sh
python3.12 -m venv ~/wake && . ~/wake/bin/activate && pip install -r wake-training/requirements.txt
cd wake-training && D=~/wake-data && mkdir -p $D/models
for f in melspectrogram embedding_model; do curl -L -o $D/models/$f.onnx https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/$f.onnx; done
sha256sum $D/models/*.onnx                  # embedding_model 70d16429..., melspectrogram ba2b0e0f...
python sources.py $D                        # 11 GB to download
export OMP_NUM_THREADS=1                    # these three use one process per core
P=okay_nocti                                # or nocti, hey_jarvis: see phrases.py
python make_clips.py --voice $D/raw/voices/en-us-libritts-high.onnx --phrase $P --out $D/clips/$P      # nocti: --reuse $D/clips/okay_nocti saves time
python make_features.py $D --phrase $P --clips $D/clips/$P --models $D/models --hours 24
unset OMP_NUM_THREADS
python train.py $D --phrase $P --out $D/$P.tflite                                                     # nocti: with --per-hour 2
```

To compare, make the test phrases with `make_test_clips.py` (it needs Kokoro's two files, and for "Hey Jarvis" a copy of
[Picovoice's benchmark](https://github.com/Picovoice/wake-word-benchmark)), then run `evaluate.py` for the models alone or `evaluate_whole.py` with the
assistant's check. All explain their options with `--help`. For a second phrase, `--reuse` takes over recordings of the same words, and the ordinary sound is reused. Our `nocti` was made
with `--reuse` from `okay_nocti` and from an earlier `nocti` without openings.
`WAKE_MODELS=$D/models python test_wake_training.py` checks that training sees the same numbers as the container.
