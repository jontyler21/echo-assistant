# A local model

Without a model, the assistant understands a fixed set of phrases and what Home Assistant understands. A local model lets you say it in your own words: it decides what
you want and which action to take, answers simple questions itself, and stays quiet when you were not talking to it. It runs on your computer and is optional.

    python3 setup/echo_setup.py model

The command looks at the memory, processor and graphics card, names what fits, and asks before it downloads anything. Then it tests the model
here with 36 made-up requests, as the assistant would ask them; nothing is carried out. It switches the model on only if it picks the right actions
fast enough. If one is too slow or too inaccurate, it tries the next smaller one. If none passes, it says so and changes nothing.

| This computer | What is tried first |
|---|---|
| NVIDIA, AMD or Intel Arc graphics card with 5 GB free | Nemotron 3.5 Bolt E4B (6.2 GB to download) |
| such a card with 3 GB free | Gemma 4 E2B (3.3 GB) |
| no such card, at least 8 GB of memory and 2 processor cores | Gemma 4 E2B |
| less, or a processor without AVX2 (older than about 2013) | none: fixed phrases |

The smallest model takes about 3 GB more memory and 3 GB more disk than the rest of the assistant.

| Command | What it does |
|---|---|
| `model --show` | only looks |
| `model --choose NAME` | takes another model than the one suggested |
| `model --test` | runs all made-up requests against the running model |
| `model --off` | goes back to the fixed phrases; run `install --start` after it |

**A model server of your own.** Any server on this computer with an OpenAI-style interface and tool calling works too. Under `[local_model]` in the settings
set `enabled = true`, `server = "own"`, the port and the model's name.

## What the limits rest on

Measured in December 2026.

- **Measured** on one computer with an Intel i5-12600KF and an NVIDIA RTX 3090 Ti. On the card a typical request took 0.1 to 0.2 seconds. Bolt E4B used 3.6 GB of
  its memory and Gemma 4 E2B 1.7 GB. Gemma 4 E2B chose the right action for 21 of 22 requests in every run.
- **Measured** on GitHub's test computers, with two cores, 16 GB of memory and no graphics card: Gemma 4 E2B took 0.9 to 2.2 seconds for a typical request and up to 7 for two timers at once.
- **Imitated** on the same computer, by allowing the model fewer cores and less memory: 2, 4 and 6 cores, and computers with 8 and 16 GB. Gemma 4 E2B took
  0.9 to 1.9 seconds for a typical request. Bolt E4B took 2 to 3.3 seconds and chose no better there, so without a graphics card it is only used if you ask for
  it with `--choose nemotron-3.5-bolt-e4b`. A real small computer is probably slower than its imitation.
- **Not tried:** AMD and Intel graphics cards, older or smaller NVIDIA cards, and AMD processors. The test on your computer decides there, as everywhere.
- **No model is perfect at staying quiet.** With the follow-up microphone open, the models alone take about four in ten remarks between people for a request.
  So the assistant also looks at how unsure the model was and how the sentence is worded, and stays silent when the two together speak against a request. Measured on GitHub's test
  computers with 320 remarks and 650 requests that were not used to build this:

  | | reacted to a remark: model alone | now | missed a request: model alone | now |
  |---|---|---|---|---|
  | Gemma 4 E2B | 128 of 320 | 34 | 36 of 650 | 29 |
  | Nemotron 3.5 Bolt E4B | 137 of 320 | 77 | 7 of 650 | 8 |

  A typical answer took less than 0.1 seconds longer. These were typed sentences, not recordings of a real room. After a tap on the screen, or with its name in the
  sentence, the model decides alone. `python3 tests/talk/measure.py --help` says how to measure again.
