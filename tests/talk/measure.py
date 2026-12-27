#!/usr/bin/env python3
"""How often does the assistant react to talk that is not for it, and how often does it miss a request? Nothing is carried out.

    python3 tests/talk/measure.py PORT [--held-back] [--public]

PORT is where a model server already runs (`port` under [local_model] in settings.toml, or a llama-server that you started). Without --held-back
the practice lines are used. Change echo_addressed.py or the instructions only by what those show, and look at the held-back ones once, at the end.
Once looked at they are practice too: move them there and write new ones.
--public adds lines that other people collected, fetched from huggingface.co and not kept: voice commands (MASSIVE, Apache 2.0), written everyday
dialogues (DailyDialog, CC BY-NC-SA 4.0) and telephone conversations (Switchboard). Half of all lines come right after an exchange, as in the
follow-up window. Each line is asked once and counted twice: by the model's own choice alone, and with echo_addressed.py. Standard library only."""
import argparse
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "setup"), str(ROOT / "echo-listener")]
import echo_brain as B  # noqa: E402
import local_model  # noqa: E402

DATASETS = "https://huggingface.co/datasets/"
NOT_OURS = ("takeaway", "email", "transport", "social", "general_quirky", "general_greet", "iot_cleaning", "iot_coffee", "iot_wemo", "cooking_query")    # MASSIVE has things that Jarvis does not do
NOW = dt.datetime(2026, 12, 23, 17, 5)


def fetch(path):
    with urllib.request.urlopen(DATASETS + path, timeout=120) as r:
        return r.read()


def tidy(t):
    """The collections write "do n't" and "I ' m"."""
    t = re.sub(r"\s+([,.?!'])", r"\1", t.replace("\u2019", "'").replace(" n't", "n't"))
    return " ".join(re.sub(r"'\s+(?=(?:s|t|re|ve|ll|d|m)\b)", "'", t).split())


def some(texts, n, skip):
    """Always the same n lines, in no particular order, after the first `skip`."""
    return sorted(set(texts), key=lambda t: hashlib.sha256(t.encode()).hexdigest())[skip:skip + n]


def alternate(source, wanted, texts, exchanges):
    """Every second line comes after an exchange."""
    ex = list(exchanges.values())
    return [(source, wanted, t, ex[(i // 2) % len(ex)] if i % 2 else None) for i, t in enumerate(texts)]


def own_lines(half):
    d = json.loads((ROOT / "tests" / "talk" / "lines.json").read_text())
    ex, d = d["exchanges"], d[half]
    return ex, alternate("made up", False, d["talk"], ex) + alternate("made up", True, d["requests"], ex) + [("follow-ups", True, t, ex[k]) for t, k in d["follow_ups"]]


def public_lines(half, ex):
    held = half == "held_back"
    requests, first_request, talk, first_talk = (600, 900, 150, 675) if held else (160, 0, 120, 0)          # what lies before the first ones was used while the weights were chosen
    rows = [json.loads(line) for line in gzip.decompress(fetch(f"mteb/amazon_massive_intent/resolve/main/{'test' if held else 'train'}/en.json.gz")).decode().splitlines() if line.strip()]
    out = alternate("MASSIVE", True, some((tidy(r["text"]) for r in rows if not r["label"].startswith(NOT_OURS)), requests, first_request), ex)
    z = zipfile.ZipFile(io.BytesIO(fetch(f"roskoN/dailydialog/resolve/main/{'test' if held else 'validation'}.zip")))
    daily = [tidy(u) for f in z.namelist() if re.search(r"dialogues_(?!act|emotion)\w+\.txt$", f) for line in z.read(f).decode().splitlines() for u in line.split("__eou__")]
    csv.field_size_limit(10 ** 9)
    calls = csv.DictReader(io.StringIO(fetch("Aman279/Cleaned_Switchboard_Corpus/resolve/main/cleaned_switchboard.csv").decode()))
    phone = [tidy(u) for i, r in enumerate(calls) if i % 2 == held for u in json.loads(r["turns"])["utterance"]]
    for source, texts in (("DailyDialog", daily), ("Switchboard", phone)):
        out += alternate(source, False, some((t for t in texts if 3 <= len(t.split()) <= 22), talk, first_talk), ex)
    return out


def ask(port, text, exchange):
    """-> (the model's own choice, the choice after echo_addressed, seconds for each)."""
    first = []

    def post(body):
        t = time.monotonic()
        reply = local_model.post(port, body, 120)
        if not first:
            try:
                first.append((B.parse(reply)[0].name, time.monotonic() - t))
            except B.Bad:           # it will be asked again
                pass
        return reply
    history = [{"role": r, "content": c} for r, c in zip(("user", "assistant"), exchange or ())]
    facts = [B.OPEN_MIC, "timers: 10 minute timer 9 minutes left" if exchange and "timer" in exchange[0] else "no timers", "no music"]
    t = time.monotonic()
    try:
        said = re.sub(r"^(?:hey )?olly\b\s*|\s*\bolly$", "", text)        # what the assistant is called in MASSIVE
        got = B.decide(post, said, history, NOW, facts, said != text)[0].name
    except B.Bad:
        got = "nothing usable"
    name, s = first[0] if first else (got, time.monotonic() - t)
    return name, got, s, time.monotonic() - t


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("port", type=int)
    p.add_argument("--held-back", action="store_true")
    p.add_argument("--public", action="store_true")
    a = p.parse_args()
    half = "held_back" if a.held_back else "practice"
    exchanges, lines = own_lines(half)
    if a.public:
        lines += public_lines(half, exchanges)
    local_model.warm(a.port)
    count, times = {}, []
    for i, (source, wanted, text, exchange) in enumerate(lines, 1):
        alone, got, s_alone, s = ask(a.port, text, exchange)
        times.append((s_alone, s))
        c = count.setdefault((wanted, source), [0, 0, 0])
        c[0] += (alone == "ignore") == wanted
        c[1] += (got == "ignore") == wanted
        c[2] += 1
        if (got == "ignore") == wanted and not a.held_back:
            print(f"  {'missed ' if wanted else 'reacted'} {text[:100]}" + ("" if wanted else f"  -> {got}"))
        if i % 50 == 0:
            print(f"{i} of {len(lines)}", file=sys.stderr)
    print(f"\n{'':34}model alone   as it is now")
    for wanted, title in ((False, "reacted to talk"), (True, "missed requests")):
        rows = [(s, c) for (w, s), c in count.items() if w == wanted]
        for source, (x, y, n) in [*rows, ("all", [sum(c[k] for _, c in rows) for k in range(3)])]:
            print(f"{title + ', ' + source:34}{x:4} of {n:<5} {y:4} of {n}")
    for k, title in enumerate(("model alone", "as it is now")):
        t = sorted(x[k] for x in times)
        print(f"{title}: a typical answer {t[len(t) // 2]:.2f} s, nine of ten within {t[int(len(t) * 0.9)]:.2f} s")


if __name__ == "__main__":
    main()
