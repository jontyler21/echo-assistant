# Our own "Hey Jarvis" model

The assistant normally listens with the `hey_jarvis` model of [openWakeWord](https://github.com/dscripka/openWakeWord), which may not be used
commercially (CC BY-NC-SA 4.0). This folder trains a replacement from material without that limit. The result is
`echo-ops/containers/wake-model/own/hey_jarvis.tflite`.

**It is experimental and switched off.** It was tested with synthetic voices, with recordings of real people saying "Jarvis", and in simulated rooms. It has
not been tried by a person in front of an Echo.

## Try it

1. In `~/.config/echo-assistant/settings.toml`, under `[assistant]`, set `wake_model = "own"`.
2. Run `python3 setup/echo_setup.py install`, then the "containers" command it prints.
3. Say "Hey Jarvis" from the places you normally use, with the television on and off. To go back, set `wake_model = "builtin"` and repeat step 2.

## How it compares

Both models at the assistant's threshold (0.5), on voices, rooms, noise and recordings that were not used in training. `results.json` has all numbers.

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
- "Jarvis" as a product name is a separate question: Marvel has [opposed a trademark](https://www.goodmans.ca/insights/post/goodmans-ip-blog/marvel-and-nimbix-oppose-blackberry-jarvis-trademark)
  on it before. This is not legal advice.
- The model itself is under this repository's [licence](../LICENSE).

## Train it again

It needs Linux, Python 3.12, 4 processor cores, 16 GB of memory, 60 GB of disk and about three hours. No graphics card.

```sh
python3.12 -m venv ~/wake && . ~/wake/bin/activate && pip install -r wake-training/requirements.txt
cd wake-training && D=~/wake-data && mkdir -p $D/models
for f in melspectrogram embedding_model; do curl -L -o $D/models/$f.onnx https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/$f.onnx; done
sha256sum $D/models/*.onnx                  # embedding_model 70d16429..., melspectrogram ba2b0e0f...
python sources.py $D                        # 11 GB to download
export OMP_NUM_THREADS=1                    # these three use one process per core
python make_clips.py --voice $D/raw/voices/en-us-libritts-high.onnx --out $D/clips
python make_features.py $D --clips $D/clips --models $D/models --hours 24
unset OMP_NUM_THREADS
python train.py $D --out $D/hey_jarvis.tflite
```

To compare, make the test phrases with `make_test_clips.py` (it needs Kokoro's two files and a copy of
[Picovoice's benchmark](https://github.com/Picovoice/wake-word-benchmark)), then run `evaluate.py`; both explain their options with `--help`.
`WAKE_MODELS=$D/models python test_wake_training.py` checks that training sees the same numbers as the container.
