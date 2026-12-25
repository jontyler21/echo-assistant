#!/usr/bin/env python3
"""Can a new user still get everything the setup fetches? Asks the real servers. GitHub runs it every week, because an owner can replace or remove a
file at any time without anything changing here.

  check_downloads.py models      every model, whole, against its checksum (about 1 GB; one after the other, nothing is kept)
  check_downloads.py images      every container image is there, for x86_64, under its pinned digest
  check_downloads.py packages    every Python package lock installs with its checksums (needs uv)
  check_downloads.py local       the model server whole, and that each local model is there with its pinned checksum (together about 10 GB, not fetched)
  check_downloads.py web         the script that the Echo's news page loads still has its checksum

Without an argument it checks all five. Exit 0 = everything is there."""
import base64, hashlib, json, re, subprocess, sys, tempfile, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import downloads
import echo_setup
import local_model

MANIFESTS = "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"


def models():
    """-> (name, problem or None) for every file, and for every address of a file that has several."""
    files = [(name, url, want, size) for _folder, name, want, size, urls in echo_setup.MODELS for url in ([urls] if isinstance(urls, str) else urls)]
    for name, url, want, size in files:
        with tempfile.TemporaryDirectory() as t:
            try:
                downloads.fetch(url, Path(t) / "file", want, size)
                yield f"{name} from {url}", None
            except downloads.DownloadError as e:
                yield f"{name} from {url}", str(e)


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_a):
        return None


def published(url):
    """-> (SHA-256, bytes) that Hugging Face gives for a file, in the answer that leads on to its storage."""
    try:
        r = urllib.request.build_opener(_Stay).open(urllib.request.Request(url, method="HEAD"), timeout=60)
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        r = e
    with r:
        return (r.headers.get("X-Linked-ETag") or "").strip('"'), int(r.headers.get("X-Linked-Size") or 0)


def local():
    r = local_model.RUNTIME
    with tempfile.TemporaryDirectory() as t:
        try:
            downloads.fetch(r.url, Path(t) / "file", r.sha256, r.size)
            yield f"model server {r.tag}", None
        except downloads.DownloadError as e:
            yield f"model server {r.tag}", str(e)
    for m in local_model.MODELS:
        try:
            got = published(m.source)
            yield m.title, None if got == (m.sha256, m.size) else f"the publisher now gives checksum and size {got}"
        except OSError as e:
            yield m.title, str(e)


def pinned_images(text):
    """-> [(registry, repository, digest)] of a compose file; an image without a digest is an error."""
    out = []
    for image in re.findall(r"^\s*image:\s*(\S+)", text, re.M):
        m = re.fullmatch(r"(?:([a-z0-9.-]+\.[a-z]+)/)?([a-z0-9._/-]+)@(sha256:[0-9a-f]{64})", image)
        if not m:
            raise ValueError(f"{image} is not pinned by its digest")
        registry, name, digest = m.groups()
        out.append((registry or "registry-1.docker.io", name if registry or "/" in name else "library/" + name, digest))
    return out


def registry_get(registry, path, accept):
    """GET from a container registry, with the anonymous token that it asks for."""
    request = urllib.request.Request(f"https://{registry}/v2/{path}", headers={"Accept": accept})
    try:
        return urllib.request.urlopen(request, timeout=60).read()
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        ask = dict(re.findall(r'(\w+)="([^"]*)"', e.headers["WWW-Authenticate"]))
    with urllib.request.urlopen(f"{ask['realm']}?service={ask['service']}&scope={ask['scope']}", timeout=60) as r:
        request.add_unredirected_header("Authorization", "Bearer " + json.load(r)["token"])
    return urllib.request.urlopen(request, timeout=60).read()


def image_problem(raw, digest, config):
    """raw: the manifest. config: digest -> the configuration's JSON, asked only for an image without a list of platforms."""
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        return "the registry sent something else than this digest"
    manifest = json.loads(raw)
    if "manifests" in manifest:
        ok = any(m.get("platform", {}).get("architecture") == "amd64" and m["platform"].get("os") == "linux" for m in manifest["manifests"])
    else:
        ok = json.loads(config(manifest["config"]["digest"])).get("architecture") == "amd64"
    return None if ok else "there is no x86_64 Linux version of it"


def images():
    for registry, name, digest in pinned_images((ROOT / "setup/templates/compose.yaml").read_text()):
        try:
            raw = registry_get(registry, f"{name}/manifests/{digest}", MANIFESTS)
            yield f"{registry}/{name}", image_problem(raw, digest, lambda d: registry_get(registry, f"{name}/blobs/{d}", "*/*"))
        except (OSError, ValueError, KeyError) as e:
            yield f"{registry}/{name}", f"{type(e).__name__}: {e}"


def packages():
    for lock in sorted([*(ROOT / "setup/requirements").glob("*.lock"), *(ROOT / "echo-listener").glob("*requirements.lock")]):
        with tempfile.TemporaryDirectory() as t:
            for cmd in (["uv", "venv", "--quiet", "--python", echo_setup.PYTHON, t + "/v"],
                        ["uv", "pip", "sync", "--quiet", "--no-cache", "--python", t + "/v/bin/python", "--require-hashes", "--only-binary", ":all:", str(lock)]):
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode:
                    break
        yield str(lock.relative_to(ROOT)), r.stderr.strip()[-600:] if r.returncode else None


def web():
    text = (ROOT / "web/dashboard.html").read_text()
    url = re.search(r"HLS_JS_URL = '(https://[^']+)'", text).group(1)
    kind, want = re.search(r"'(sha\d{3})-([A-Za-z0-9+/=]+)'", text).groups()
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            got = base64.b64encode(hashlib.new(kind, r.read()).digest()).decode()
        yield url, None if got == want else f"its checksum is now {kind}-{got}"
    except OSError as e:
        yield url, str(e)


def main(names):
    checks, failed = {"models": models, "images": images, "packages": packages, "local": local, "web": web}, 0
    if set(names) - set(checks):
        raise SystemExit(__doc__)
    for name in names or checks:
        for what, problem in checks[name]():
            failed += problem is not None
            print(f"{'FAIL' if problem else 'ok  '} {what}" + (f"\n     {problem}" if problem else ""), flush=True)
    print(f"{failed} failed" if failed else "Everything can be downloaded.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
