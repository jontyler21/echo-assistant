#!/usr/bin/env python3
"""manifest.json -> list.json for art.html: [{"f": file, "t": short title, "a": artist, "y": year}]. python3 -I build_list.py MANIFEST OUT"""
import json, re, sys


def short(t):
    t = re.sub(r"\s*\([^)]*\)", "", t)
    t = re.split(r",? (?:from|also known as)\b", t)[0]
    t = re.sub(r"^No\. \d+: ", "", t).strip(" ,")
    return t[:80]


m = json.load(open(sys.argv[1]))
out = [{"f": e["file"], "t": short(e["title"]), "a": e["artist"], "y": re.sub(r"\s+", " ", e["year"] or "")[:24]} for e in m["items"]]
json.dump(out, open(sys.argv[2], "w"), ensure_ascii=False, separators=(",", ":"))
print(len(out), "entries")
