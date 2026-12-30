# Third-party code and data in this repository

The project's own work is under the PolyForm Strict License 1.0.0 (`LICENSE`): source-available, noncommercial, no modifications. That licence does **not** cover
the parts below. Each keeps its own licence, and you have all the rights it gives you for that part.

## Included in this repository

The pictures in `web/weather3/` were drawn by this project's own scripts; they are not photographs or anybody else's work. (The hills can be drawn again with
`make_landscape.py`; the scripts for the clouds, rain and glass are not included.) Product and company names belong
to their owners.

| What | Where | Licence |
|---|---|---|
| MapLibre GL JS 5.24.1 | `phone-remote/vendor/maplibre-gl.js` and `maplibre-gl.css`, inlined in `phone-remote/index.html` | BSD 3-Clause, `licenses/maplibre-gl-js.txt` |
| Protomaps PMTiles | `phone-remote/vendor/pmtiles.js`, inlined in `index.html` | BSD 3-Clause, `licenses/pmtiles.txt` |
| Protomaps basemaps | `phone-remote/vendor/basemaps.js`, inlined in `index.html` | BSD 3-Clause, `licenses/protomaps-basemaps.md` |
| small libraries inside those map files (pbf, earcut, gl-matrix, fflate and others) | the same files | MIT, ISC and BSD, all in `licenses/map-libraries-bundled.txt` |
| wyoming-openwakeword | `echo-ops/containers/wake-patch/`: `orig/` is the unchanged upstream copy, `handler.py` is changed (it reports the score of each detection) | Apache 2.0, `licenses/wyoming-openwakeword-Apache-2.0.txt` |
| 25 class names from the AudioSet ontology, by Google | `echo-listener/testdata/yamnet_labels_subset.txt` | CC BY-SA 4.0, <https://creativecommons.org/licenses/by-sa/4.0/>; taken from <https://github.com/audioset/ontology>, a selection without changes |
| Painting titles, artists and links | `echo-ops/art-20261125/` | facts; each entry records its source's licence. The pictures are not included |

## Downloaded at setup, not included

These are separate programs and files that your computer fetches from their publishers. They are not part of this repository.

| What | From | Licence | Checked by |
|---|---|---|---|
| Parakeet TDT 0.6B v2 by NVIDIA (speech to text, 661 MB) | the sherpa-onnx maintainer's Hugging Face repository (csukuangfj), one fixed commit | CC BY 4.0 | checksum in `setup/echo_setup.py` |
| Kokoro 1.0 voice by hexgrad (354 MB) | the thewh1teagle/kokoro-onnx releases on GitHub | Apache 2.0 | checksum in `setup/echo_setup.py` |
| llama.cpp b13704 (runs the local model, 30 MB), only with `model` | the ggml-org/llama.cpp releases on GitHub | MIT | checksum in `setup/local_model.py`, the one GitHub shows for it |
| Gemma 4 E2B by Google (local model, 3.3 GB), only if you accept it | Google's Hugging Face repository, one fixed commit | Apache 2.0 | checksum in `setup/local_model.py`, the one Hugging Face shows for it |
| Nemotron 3.5 Bolt E4B by NVIDIA, made from Google's Gemma 4 (local model, 6.2 GB), only if you accept it | NVIDIA's Hugging Face repository, one fixed commit | OpenMDW 1.1; Gemma 4 is Apache 2.0 | checksum in `setup/local_model.py`, the one Hugging Face shows for it |
| YAMNet by Google (sound classes, 4 MB) | Google's MediaPipe model storage | Apache 2.0 | checksum in `setup/echo_setup.py` |
| `hey_jarvis` wake word, from openWakeWord by David Scripka; used only with `wake_word = "hey jarvis"`, but always downloaded | inside the `rhasspy/wyoming-openwakeword` image | **CC BY-NC-SA 4.0: not for commercial use** | image digest |
| the sound models under every openWakeWord wake word: `embedding_model` by Google, `melspectrogram` by David Scripka | inside the same image | Apache 2.0 for Google's model, as openWakeWord's README says; see [wake-training](wake-training/README.md#licences) | image digest |
| hls.js 1.5.20 (plays news videos on the Echo's page) | cdnjs.cloudflare.com, when a video is opened | Apache 2.0 | checksum in `web/dashboard.html` |
| Python packages | PyPI | each package's own. phonemizer and espeak-ng, which the voice uses, are GPL 3.0 | the `.lock` files, with hashes |
| Containers | Docker Hub and GitHub's registry | each project's own | digests in `setup/templates/compose.yaml` |

The publishers of the speech, voice and sound models give no checksum for these files, so those checksums were taken from the official downloads on 2026-12-23. They
show that a file has not changed since then, not who made it.

## What this means for you

Using it at home is fine under all of these. Selling it, or a device with it, is not possible with the `hey_jarvis` model,
which the container has inside even when it is not used. The project's own models ("Nocti", "Okay Nocti", and "Hey Jarvis" with `wake_model = "own"`) were made without non-commercial material: [wake-training](wake-training/README.md) lists what went in, with credits. Passing on a bundle that
contains the voice packages brings the GPL's conditions with it; this repository only tells your computer to download them.
