#!/usr/bin/env python3
"""Idle art images. Build or rebuild the 960x480 image set.

  art_fetch.py pick    RAWDIR OUTDIR   download the works in picks.json (HTTPS, official APIs only) into the NEW EMPTY RAWDIR,
                                       verify, resize into OUTDIR, write OUTDIR/../manifest.json
  art_fetch.py rebuild MANIFEST RAWDIR OUTDIR   re-download exactly the manifest's source URLs, verify the source sha256
                                       (and Commons' published sha1), resize
Downloaded files are untrusted data: only decoded by Pillow, never executed. Run with python3 -I.
"""
import hashlib, io, json, os, re, subprocess, sys, time, urllib.parse
from PIL import Image

W, H = 960, 480
BG = (11, 11, 13)
MAXB = 250_000
UA_COMMONS = "echo-art-fetch/1.0 (personal wall display)"


def curl(url, ua=None, binary=False, maxtime=120):
    time.sleep(0.5)                                  # be polite, and Met's CDN blocks bursts
    cmd = ["curl", "-sS", "--fail", "--proto", "=https", "--tlsv1.2", "-m", str(maxtime), "-L", "--max-filesize", str(40_000_000)]
    if ua:
        cmd += ["-A", ua]
    r = subprocess.run(cmd + [url], capture_output=True)
    if r.returncode:
        raise RuntimeError(f"curl {r.returncode} {url}: {r.stderr.decode()[:200]}")
    return r.stdout if binary else json.loads(r.stdout)


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def decode(b):
    im = Image.open(io.BytesIO(b))
    if im.format not in ("JPEG", "PNG"):
        raise ValueError(f"not JPEG/PNG: {im.format}")
    im.load()
    return im.convert("RGB")


def render(im):
    """960x480: crop to cover when the picture is already wide (>= 1.75), else fit with a dark letterbox."""
    w, h = im.size
    r = w / h
    if r >= 1.75:
        if r > 2.0:
            nw = round(h * 2.0); im = im.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
        else:
            nh = round(w / 2.0); im = im.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
        return im.resize((W, H), Image.LANCZOS)
    s = min(W / w, H / h)
    nw, nh = max(1, round(w * s)), max(1, round(h * s))
    can = Image.new("RGB", (W, H), BG)
    can.paste(im.resize((nw, nh), Image.LANCZOS), ((W - nw) // 2, (H - nh) // 2))
    return can


def encode(img):
    for q in (86, 82, 78, 74, 70, 66, 62):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, optimize=True, progressive=False)
        if buf.tell() <= MAXB:
            break
    return buf.getvalue()


def strip(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


def fetch_aic(i):
    api = f"https://api.artic.edu/api/v1/artworks/{i}?fields=id,title,artist_title,date_display,image_id,is_public_domain"
    a = curl(api)["data"]
    if not a.get("is_public_domain") or not a.get("image_id"):
        raise ValueError("not public domain / no image")
    url = f"https://www.artic.edu/iiif/2/{a['image_id']}/full/1200,/0/default.jpg"
    return dict(source="aic", source_id=str(i), title=a["title"], artist=a.get("artist_title") or "Unknown", year=a.get("date_display") or "",
                page=f"https://www.artic.edu/artworks/{i}", url=url, api=api,
                license="CC0 1.0 (Art Institute of Chicago Public Domain, is_public_domain=true in the API)", published_checksum=None)


def fetch_met(i):
    api = f"https://collectionapi.metmuseum.org/public/collection/v1/objects/{i}"
    o = curl(api)
    if not o.get("isPublicDomain") or not o.get("primaryImage"):
        raise ValueError("not public domain / no image")
    return dict(source="met", source_id=str(i), title=o["title"], artist=o.get("artistDisplayName") or "Unknown", year=o.get("objectDate") or "",
                page=o.get("objectURL"), url=o["primaryImage"], api=api,
                license="CC0 1.0 (The Met Open Access, isPublicDomain=true in the API)", published_checksum=None)


def fetch_commons(p):
    t = "File:" + p["file"]
    api = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "query", "titles": t, "prop": "imageinfo", "iiprop": "url|sha1|size|mime|extmetadata", "format": "json"})
    d = curl(api, ua=UA_COMMONS)
    page = next(iter(d["query"]["pages"].values()))
    ii = page["imageinfo"][0]
    lic = strip(ii["extmetadata"].get("LicenseShortName", {}).get("value", ""))
    if not re.search(r"public domain|pd|cc0", lic, re.I):
        raise ValueError(f"Commons licence is {lic!r}, not public domain")
    if ii["size"] > 20_000_000:
        raise ValueError("original too large")
    return dict(source="commons", source_id=p["file"], title=p["title"], artist=p["artist"], year=p["year"],
                page=ii["descriptionurl"], url=ii["url"].split("?")[0], api=api,
                license=f"{lic} (Wikimedia Commons; artist died over 100 years ago)", published_checksum={"sha1": ii["sha1"]})


def download(e, raw, ua):
    b = curl(e["url"], ua=ua, binary=True)
    pc = e.get("published_checksum")
    if pc:
        if hashlib.sha1(b).hexdigest() != pc["sha1"]:
            raise ValueError("Commons sha1 mismatch")
        e["checksum_note"] = "published sha1 from the Commons API verified"
    else:
        e["checksum_note"] = "the source API publishes no checksum; sha256 is ours (trust on first download)"
    decode(b)                                        # must be a real JPEG/PNG
    e["source_sha256"] = sha256(b)
    e["source_bytes"] = len(b)
    open(os.path.join(raw, f"{e['n']:03d}.src"), "wb").write(b)
    return b


def main():
    mode = sys.argv[1]
    if mode == "pick":
        raw, out = sys.argv[2], sys.argv[3]
        os.makedirs(raw)                             # fails if it already exists: must be new
        os.makedirs(out, exist_ok=True)
        picks = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "picks.json")))
        jobs = [("aic", i) for i in picks["aic"]] + [("met", i) for i in picks["met"]] + [("commons", p) for p in picks["commons"]]
        entries, n = [], 0
        for kind, x in jobs:
            try:
                e = {"aic": fetch_aic, "met": fetch_met, "commons": fetch_commons}[kind](x)
                n += 1
                e["n"] = n
                b = download(e, raw, UA_COMMONS if kind == "commons" else None)
                im = decode(b)
                if im.width / im.height < 1.2:
                    os.remove(os.path.join(raw, f"{n:03d}.src")); n -= 1
                    print("skip (portrait)", kind, x); continue
                e["src_size"] = list(im.size)
                e["rendered"] = "cover-crop" if im.width / im.height >= 1.75 else "fit with dark letterbox"
                j = encode(render(im))
                open(os.path.join(out, f"{n:03d}.jpg"), "wb").write(j)
                e["file"] = f"{n:03d}.jpg"; e["final_sha256"] = sha256(j); e["final_bytes"] = len(j)
                entries.append(e)
                print(n, kind, e["title"][:50], len(j))
            except Exception as ex:
                n = n if n == len(entries) else len(entries)
                print("FAILED", kind, x, ex)
        man = {"built": time.strftime("%Y-%m-%d %H:%M"), "size": [W, H], "tool": "echo-ops/art-20261125/art_fetch.py", "items": entries}
        json.dump(man, open(os.path.join(os.path.dirname(out.rstrip("/")), "manifest.json"), "w"), indent=1, ensure_ascii=False)
        print("items", len(entries))
    elif mode == "rebuild":
        man, raw, out = sys.argv[2], sys.argv[3], sys.argv[4]
        os.makedirs(raw); os.makedirs(out, exist_ok=True)
        bad = drift = 0
        for e in json.load(open(man))["items"]:
            try:
                b = curl(e["url"], ua=UA_COMMONS if e["source"] == "commons" else None, binary=True)
                if e.get("published_checksum") and hashlib.sha1(b).hexdigest() != e["published_checksum"]["sha1"]:
                    raise ValueError("Commons sha1 mismatch")
                if sha256(b) != e["source_sha256"]:
                    raise ValueError("source sha256 differs from the manifest (the museum changed the file)")
                im = decode(b)
                open(os.path.join(raw, e["file"] + ".src"), "wb").write(b)
                j = encode(render(im))
                open(os.path.join(out, e["file"]), "wb").write(j)
                if sha256(j) != e["final_sha256"]:
                    drift += 1; print("note: re-rendered bytes differ (Pillow version); manifest hash not matched:", e["file"])
            except Exception as ex:
                bad += 1; print("FAILED", e["file"], ex)
        print("done; failed", bad, "render drift", drift)
        sys.exit(1 if bad else 0)


main()
