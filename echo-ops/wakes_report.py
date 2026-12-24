#!/usr/bin/env python3
"""Summarize the listener's wake log (~/.local/state/echo-listener/wakes.jsonl and its .1-.3 copies).

Run by hand:  python3 -I echo-ops/wakes_report.py [--days N] [--print]
It writes ~/.local/state/echo-listener/wake-stats.md (and nothing else); --print shows the text instead.

Counts wakes by hour and by outcome, and the false-wake rate by likely cause. A false wake is one where
nothing was heard, the transcript was empty, the model judged it not addressed (ignored), or Home Assistant's
no-match reply was spoken into the room. Since 2026-11-28 the patched wake container reports the model's score
(probability on the detecting frame) and the max since the previous detection; rows from before that, or from the
stock image, have no score. The note shows score histograms by real vs false wakes and, with enough scored wakes,
a threshold PROPOSAL only. Nothing here changes the threshold. Synthetic rows (test harness) are skipped.
Since 2026-11-29 rows may carry the wake STT gate's result (gate_match, gate_ms; echo-listener/echo_wakegate.py);
the note then counts gate results and the match rate for real vs false wakes. A "gate_reject" row is a wake the
gate dropped before the ack (gate on); it is counted apart and is neither real nor false here.
"""
import argparse
import collections
import datetime
import glob
import json
import os

LOG = os.path.expanduser("~/.local/state/echo-listener/wakes.jsonl")
NOTE = os.path.expanduser("~/.local/state/echo-listener/wake-stats.md")

GROUP = {"command": "real", "answered": "real", "no_speech": "empty", "empty": "empty",
         "ignored": "ignored", "ha_reply": "spoke (HA no-match)", "silent": "silent", "gate_reject": "gate reject"}
FALSE = {"no_speech", "empty", "ignored", "ha_reply"}
THRESHOLD = 0.5           # the wake container's threshold (image default; not set in the recreate scripts)
SCORE_BINS = [0.5, 0.6, 0.7, 0.8, 0.9, 1.0001]
MAX_BINS = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5001]
PROPOSE_MIN = 30          # scored wakes needed before any threshold proposal
PROPOSE_MIN_FALSE = 5
KEEP_REAL = 0.95          # a proposal must keep at least this share of real wakes
POST_TTS_S = 15.0         # a wake this soon after the Echo spoke may be its own echo
LOUD_DBFS = -35.0         # the second before the wake was loud (talk, TV, music)


def load(path=LOG):
    rows = []
    for p in sorted(glob.glob(path + ".*"), reverse=True) + [path]:
        try:
            with open(p) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and not r.get("synthetic"):
                        rows.append(r)
        except OSError:
            continue
    rows.sort(key=lambda r: r.get("ts") or 0)
    return rows


def causes(r):
    out = []
    s = r.get("since_tts_s")
    if s is not None and -5 <= s < POST_TTS_S:
        out.append("soon after the Echo spoke (<15 s)")
    if r.get("music"):
        out.append("music playing")
    if r.get("tv_on"):
        out.append("TV on")
    b = r.get("before_rms_dbfs")
    if b is not None and b > LOUD_DBFS:
        out.append("loud room before the wake (> -35 dBFS)")
    return out or ["none of these"]


def _hist(vals, bins):
    out = [0] * (len(bins) - 1)
    for v in vals:
        for i in range(len(bins) - 1):
            if bins[i] <= v < bins[i + 1]:
                out[i] += 1
                break
    return out


def scores(rows):
    """{"real": [...], "false": [...]} of score and of score_max_since_last, scored rows only."""
    sc = {"real": [], "false": []}
    mx = {"real": [], "false": []}
    for r in rows:
        s = r.get("score")
        if not isinstance(s, (int, float)):
            continue
        k = "false" if r.get("outcome") in FALSE else ("real" if GROUP.get(r.get("outcome")) == "real" else None)
        if k is None:
            continue
        sc[k].append(float(s))
        m = r.get("score_max_since_last")
        if isinstance(m, (int, float)):
            mx[k].append(float(m))
    return sc, mx


def propose(sc):
    """A threshold PROPOSAL (never applied): the highest candidate that keeps >= KEEP_REAL of real wakes and
    drops at least one false wake. None when there is too little data or no candidate helps."""
    real, false = sc["real"], sc["false"]
    if len(real) + len(false) < PROPOSE_MIN or len(false) < PROPOSE_MIN_FALSE or not real:
        return None
    best = None
    for i in range(1, 10):
        t = round(THRESHOLD + 0.05 * i, 2)
        kept = sum(1 for v in real if v > t) / len(real)
        dropped = sum(1 for v in false if v <= t)
        if kept >= KEEP_REAL and dropped:
            best = {"threshold": t, "real_kept": kept, "false_dropped": dropped, "false_n": len(false),
                    "real_n": len(real)}
    return best


def gate_stats(rows):
    """Wake STT gate results, or None when no row has gate_match. by_result counts true / false / null and
    gate_reject; rate[k] = (matched, checked) over real or false wakes with a non-null gate_match."""
    gated = [r for r in rows if "gate_match" in r]
    if not gated:
        return None
    by = collections.Counter()
    rate = {"real": [0, 0], "false": [0, 0]}
    ms = []
    for r in gated:
        g = r.get("gate_match")
        if r.get("outcome") == "gate_reject":
            by["rejected (gate on)"] += 1
        else:
            by[{True: "match", False: "no match", None: "no answer (null)"}.get(g, "no answer (null)")] += 1
        if isinstance(r.get("gate_ms"), (int, float)):
            ms.append(r["gate_ms"])
        k = "false" if r.get("outcome") in FALSE else ("real" if GROUP.get(r.get("outcome")) == "real" else None)
        if k and isinstance(g, bool):
            rate[k][1] += 1
            rate[k][0] += g
    ms.sort()
    return {"n": len(gated), "by_result": dict(by), "rate": {k: tuple(v) for k, v in rate.items()},
            "ms_median": ms[len(ms) // 2] if ms else None, "ms_max": ms[-1] if ms else None}


def summarize(rows, days=None, now=None):
    now = now or datetime.datetime.now().timestamp()
    if days:
        rows = [r for r in rows if (r.get("ts") or 0) >= now - days * 86400]
    by_hour = collections.Counter()
    by_group = collections.Counter()
    by_cause = collections.defaultdict(lambda: [0, 0])     # cause -> [false, total]
    for r in rows:
        by_hour[datetime.datetime.fromtimestamp(r.get("ts") or 0).hour] += 1
        by_group[GROUP.get(r.get("outcome"), "other")] += 1
        for c in causes(r):
            by_cause[c][1] += 1
            by_cause[c][0] += r.get("outcome") in FALSE
    n = len(rows)
    nf = sum(1 for r in rows if r.get("outcome") in FALSE)
    sc, mx = scores(rows)
    return {"n": n, "false": nf, "by_hour": dict(by_hour), "by_group": dict(by_group),
            "scores": sc, "max_since": mx, "proposal": propose(sc), "gate": gate_stats(rows),
            "by_cause": {k: tuple(v) for k, v in by_cause.items()},
            "first": rows[0].get("ts") if rows else None, "last": rows[-1].get("ts") if rows else None}


def render(s, days=None):
    def when(ts):
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
    lines = ["# Echo wake stats", "",
             f"Made by echo-ops/wakes_report.py on {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')} from the "
             f"listener's wake log ({'last %g days' % days if days else 'all of it'}).",
             "",
             "Each row is the listener's own measurement around a wake (levels, music, TV, time since the Echo "
             "spoke, and what followed), with no audio and no transcript. Since 2026-11-28 rows also carry the wake "
             "model's score from the patched wake container; older rows have none.", ""]
    if not s["n"]:
        lines.append("No wakes logged yet.")
        return "\n".join(lines) + "\n"
    rate = 100.0 * s["false"] / s["n"]
    lines += [f"{s['n']} wakes from {when(s['first'])} to {when(s['last'])}; {s['false']} false ({rate:.0f} %).", "",
              "## By outcome", "", "| Outcome | Wakes |", "|---|---|"]
    for g in ("real", "empty", "ignored", "spoke (HA no-match)", "silent", "gate reject", "other"):
        if s["by_group"].get(g):
            lines.append(f"| {g} | {s['by_group'][g]} |")
    lines += ["", "## False-wake rate by likely cause", "",
              "A wake can have more than one cause, so the rows overlap.", "",
              "| Cause | False / wakes | Rate |", "|---|---|---|"]
    for c, (f, t) in sorted(s["by_cause"].items(), key=lambda kv: -kv[1][1]):
        lines.append(f"| {c} | {f} / {t} | {100.0 * f / t:.0f} % |")
    lines += render_scores(s)
    lines += render_gate(s.get("gate"))
    lines += ["", "## By hour", "", "| Hour | Wakes |", "|---|---|"]
    for h in sorted(s["by_hour"]):
        lines.append(f"| {h:02d}:00 | {s['by_hour'][h]} |")
    return "\n".join(lines) + "\n"


def render_scores(s):
    sc, mx = s.get("scores") or {"real": [], "false": []}, s.get("max_since") or {"real": [], "false": []}
    lines = ["", "## Wake score by outcome", ""]
    if not (sc["real"] or sc["false"]):
        return lines + ["No scored wakes yet (the score comes from the patched wake container, from 2026-11-28)."]
    lines += [f"{len(sc['real'])} real and {len(sc['false'])} false wakes have a score. The score is the model's "
              f"probability on the frame that crossed the threshold ({THRESHOLD}), not the peak of the whole word.", "",
              "| Score | Real | False |", "|---|---|---|"]
    hr, hf = _hist(sc["real"], SCORE_BINS), _hist(sc["false"], SCORE_BINS)
    for i in range(len(SCORE_BINS) - 1):
        lines.append(f"| {SCORE_BINS[i]:.1f} to {min(1.0, SCORE_BINS[i + 1]):.1f} | {hr[i]} | {hf[i]} |")
    if mx["real"] or mx["false"]:
        lines += ["", "Highest score since the previous detection (includes the rising frames of the same wake):", "",
                  "| Max since last | Real | False |", "|---|---|---|"]
        mr, mf = _hist(mx["real"], MAX_BINS), _hist(mx["false"], MAX_BINS)
        for i in range(len(MAX_BINS) - 1):
            lines.append(f"| {MAX_BINS[i]:.1f} to {min(0.5, MAX_BINS[i + 1]):.1f} | {mr[i]} | {mf[i]} |")
    p = s.get("proposal")
    lines += ["", "### Threshold proposal (not applied)", ""]
    if p is None:
        lines.append(f"No proposal yet: it needs at least {PROPOSE_MIN} scored wakes with {PROPOSE_MIN_FALSE} false "
                     f"ones, and a threshold that keeps {KEEP_REAL:.0%} of real wakes while dropping a false one.")
    else:
        lines.append(f"Proposal for the owner, not applied: a threshold of {p['threshold']:.2f} would have kept "
                     f"{p['real_kept']:.0%} of {p['real_n']} real wakes and dropped {p['false_dropped']} of "
                     f"{p['false_n']} false ones. This is optimistic about false wakes dropped, because a wake whose "
                     f"first frame over {THRESHOLD} scored low may have scored higher a frame later. Changing the "
                     f"threshold needs the owner's yes and a container recreate.")
    return lines


def render_gate(g):
    if not g:
        return []
    lines = ["", "## Wake STT gate", "",
             f"{g['n']} wakes went through the Parakeet gate (shadow or on). Check time: median {g['ms_median']} ms, "
             f"max {g['ms_max']} ms. Nothing here changes the gate.", "", "| Gate result | Wakes |", "|---|---|"]
    for k in ("match", "no match", "no answer (null)", "rejected (gate on)"):
        if g["by_result"].get(k):
            lines.append(f"| {k} | {g['by_result'][k]} |")
    lines += ["", "Match rate by what followed the wake (wakes with a gate answer, not rejected ones):", "",
              "| Wakes | Matched / checked | Rate |", "|---|---|---|"]
    for k in ("real", "false"):
        m, n = g["rate"][k]
        lines.append(f"| {k} | {m} / {n} | {'%.0f %%' % (100.0 * m / n) if n else '-'} |")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=float, default=None, help="only the last N days")
    ap.add_argument("--print", action="store_true", help="print the note instead of writing it")
    ap.add_argument("--log", default=LOG)
    ap.add_argument("--note", default=NOTE)
    a = ap.parse_args(argv)
    text = render(summarize(load(a.log), a.days), a.days)
    if a.print:
        print(text, end="")
        return 0
    tmp = a.note + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, a.note)
    print(f"wrote {a.note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
