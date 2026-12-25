"""Fetch one pinned file, over a connection that may be slow, cut off or busy. Standard library only.

A file is known by its checksum, so it may be offered at several addresses: they are tried in order. What arrived is kept in a .part file whose name
holds the checksum. A cut connection goes on where it stopped, and so does the next run. Only a complete file with the right checksum gets its name."""
import hashlib
import http.client
import os
import re
import shutil
import time
import urllib.error
import urllib.request

TRIES = 5                   # in a row without any progress, for each address
TIMEOUT_S = 60
LONGEST_WAIT_S = 60
PROGRESS_S = 15
CHUNK = 1 << 20
MARGIN = 256 << 20          # left free on the disk
BUSY = (408, 425, 429, 500, 502, 503, 504)


class DownloadError(Exception):
    """Why the file could not be fetched, in words for the user."""


class _Replaced(Exception):
    """The address serves another file than the pinned one."""


def file_digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fetch(urls, dest, want, size, *, sleep=time.sleep, say=print):
    """urls: one https address or several. want: the file's SHA-256. size: its bytes."""
    urls = (urls,) if isinstance(urls, str) else tuple(urls)
    part = dest.with_name(f"{dest.name}.{want[:12]}.part")
    have = _size(part)
    free = shutil.disk_usage(dest.parent).free
    if free < size - have + MARGIN:
        raise DownloadError(f"not enough disk space in {dest.parent}: {dest.name} needs {(size - have + MARGIN) / 1e9:.1f} GB, {free / 1e9:.1f} GB is free")
    reasons, replaced = [], 0
    for url in urls:
        say(f"download {url} ({size / 1e6:.0f} MB)" + (f", going on after {_size(part) / 1e6:.0f} MB" if _size(part) else ""))
        try:
            _from_one(url, part, want, size, sleep, say)
            os.replace(part, dest)
            return
        except _Replaced as e:
            replaced += 1
            reasons.append(f"{url}: {e}")
        except DownloadError as e:
            reasons.append(f"{url}: {e}")
        except OSError as e:                        # the disk, not the network
            raise DownloadError(f"{part} could not be written: {e.strerror or e}") from None
    if replaced == len(urls):
        advice = (f"It was not kept. The file at that address has been changed by its owner since this version was made; nothing is wrong with your computer.\n"
                  f"Get the newest version of this folder and try again. If that does not help, please report it as an issue.\n  expected {want}")
    else:
        advice = "Check the internet connection, then run the same command again; it goes on where it stopped."
    raise DownloadError(f"{dest.name} could not be downloaded.\n  " + "\n  ".join(reasons) + "\n" + advice)


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _from_one(url, part, want, size, sleep, say):
    """Fill the .part file from one address until it is complete and right."""
    failed, resumed = 0, _size(part) > 0
    while True:
        have = _size(part)
        if have == size:
            got = file_digest(part)
            if got == want:
                return
            part.unlink()
            if not resumed:
                raise _Replaced(f"does not have the expected checksum (got {got})")
            resumed = False                         # the beginning came from an earlier run or address: once more, from the start
            continue
        if have > size:
            part.unlink()
            continue
        try:
            _request(url, part, have, size, say)
            continue
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 416 and have:
                part.unlink()
                continue
            if e.code not in BUSY:
                raise DownloadError(f"the server answered {e.code} {e.reason}") from None
            why, after = f"the server answered {e.code}", e.headers.get("Retry-After", "")
        except urllib.error.URLError as e:
            why, after = str(e.reason), ""
        except (http.client.HTTPException, TimeoutError, ConnectionError) as e:
            why, after = str(e) or type(e).__name__, ""
        if _size(part) > have:
            failed = 0
        failed += 1
        if failed >= TRIES:
            raise DownloadError(why)
        wait = min(LONGEST_WAIT_S, max(2 ** failed, int(after) if after.isdigit() else 0))
        say(f"  {why}; trying again in {wait} s")
        sleep(wait)


def _request(url, part, have, size, say):
    """One request: add what it brings to the .part file. A cut connection raises, and what came before stays."""
    request = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
    with urllib.request.urlopen(request, timeout=TIMEOUT_S) as r:
        if not r.url.startswith("https://"):
            raise DownloadError("led to an address without https")
        if have and not _continues(r, have):
            have = 0
        told = time.monotonic()
        with open(part, "ab" if have else "wb") as f:
            while True:
                data = r.read(CHUNK)
                if not data:
                    break
                have += len(data)
                if have > size:
                    f.close()
                    part.unlink()
                    raise _Replaced(f"has more than the expected {size} bytes")
                _append(f, data)
                if time.monotonic() - told >= PROGRESS_S:
                    told = time.monotonic()
                    say(f"  {have / 1e6:.0f} of {size / 1e6:.0f} MB")
        if have < size:
            if _cut_short(r):
                raise ConnectionError(f"the connection was cut after {have / 1e6:.0f} of {size / 1e6:.0f} MB")
            part.unlink()
            raise _Replaced(f"has {have} bytes instead of {size}")


def _append(f, data):
    f.write(data)


def _continues(r, have):
    """Does this answer go on from the byte that was asked for?"""
    m = re.match(r"bytes (\d+)-", r.headers.get("Content-Range") or "")
    return r.status == 206 and m is not None and int(m.group(1)) == have


def _cut_short(r):
    """Fewer bytes came than the server announced. Without an announcement a short file counts as cut, too."""
    return r.length is None or r.length > 0
