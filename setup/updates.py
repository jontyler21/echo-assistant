"""Which version is this, which one is the newest, and how do this folder's files get there? Used by echo_setup.py. Standard library only.

A release is a tag such as v0.9.0 in the repository that this folder was cloned from. Nothing here touches settings, data or services."""
import json
import os
import re
import subprocess
from pathlib import Path

PAGE = "https://github.com/jontyler21/echo-assistant/releases/tag/"
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
NOTE = "update-unfinished.json"         # in the settings folder from before the files change until everything runs on them


class UpdateError(Exception):
    """Why it cannot be done, in words for the user."""


def current(root):
    return "v" + (Path(root) / "VERSION").read_text().strip()


def number(tag):
    m = TAG.fullmatch(tag)
    if not m:
        raise UpdateError(f"{tag} is not a version; it must look like v0.9.0")
    return tuple(map(int, m.groups()))


def newest_of(tags):
    return max(filter(TAG.fullmatch, tags), key=number, default=None)


def git(root, *args, timeout=600):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_DIR") and k != "GIT_WORK_TREE"} | {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        return subprocess.run(["git", "-C", str(root), "-c", "advice.detachedHead=false", *args], text=True, capture_output=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise UpdateError("the program git is missing") from None
    except subprocess.TimeoutExpired:
        raise UpdateError("nothing was changed: git did not get an answer; is the internet connection working?") from None


def _must(r, what):
    if r.returncode:
        raise UpdateError(f"nothing was changed: {what}: {r.stderr.strip()[-400:]}")
    return r.stdout.strip()


def need_clone(root):
    r = git(root, "rev-parse", "--show-toplevel")
    if r.returncode == 0 and Path(r.stdout.strip()).resolve() == Path(root).resolve():
        return
    if "dubious ownership" in r.stderr:
        raise UpdateError(f"{root} belongs to another user; run this as the user who owns it")
    raise UpdateError(f"{root} was not made by git clone, so it cannot update itself. docs/install.md, \"A folder without git\", says how to change over; your settings and data stay")


def newest(root):
    lines = _must(git(root, "ls-remote", "--tags", "--refs", "origin", timeout=60), "the list of versions could not be read").splitlines()
    tag = newest_of(line.rpartition("refs/tags/")[2] for line in lines)
    if not tag:
        raise UpdateError("nothing was changed: there is no released version where this folder came from")
    return tag


def need_unedited(root):
    edited = _must(git(root, "status", "--porcelain", "--untracked-files=no"), "git cannot read this folder")
    if edited:
        raise UpdateError(f"nothing was changed: these files of the project were edited, and an update would lose that:\n{edited}\n"
                          f"To put the project's own files back: git -C {root} checkout -- .")


def fetch(root, tag):
    """Bring the version here without touching any file of the folder yet."""
    _must(git(root, "fetch", "--no-tags", "origin", f"+refs/tags/{tag}:refs/tags/{tag}"), f"{tag} could not be fetched")
    inside = git(root, "show", f"{tag}:VERSION").stdout.strip()
    if "v" + inside != tag:
        raise UpdateError(f"nothing was changed: the files of {tag} call themselves {inside or 'nothing'}, so this is not a complete release")


def commit(root):
    return _must(git(root, "rev-parse", "HEAD"), "git cannot read this folder")


def switch(root, tag):
    _must(git(root, "checkout", "--quiet", "--detach", f"refs/tags/{tag}"), f"the files of {tag} could not be put in place")


def same(root, commit_before, path):
    """Is this file the same as in that commit? False when nobody can tell."""
    return git(root, "diff", "--quiet", commit_before, "HEAD", "--", path).returncode == 0


def read_note(conf):
    """{'from': version, 'commit': its commit, 'to': version} of an update that is not finished, or {}."""
    try:
        note = json.loads((Path(conf) / NOTE).read_text())
        return note if all(isinstance(note[k], str) for k in ("from", "commit", "to")) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
