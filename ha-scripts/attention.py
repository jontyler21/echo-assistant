#!/usr/bin/env python3
"""Which Claude Code sessions are waiting for a human? Read-only, from each session's transcript.

A session needs attention when:
  ask      an AskUserQuestion tool call has no answer yet
  question the session is idle and its last assistant message ends with a question
  approval a tool that needs approval (Edit/Write/Bash...) has had no result for a while
           while the session is still 'busy' and the transcript has stopped moving
Nothing here writes anything or returns message text: only session names and a reason.
"""
import glob
import json
import os
import time

PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
TAIL_BYTES = 400_000
QUESTION_MAX_AGE = 1800        # an unanswered question stays relevant this long (s)
APPROVAL_AFTER = {"Edit": 25, "Write": 25, "NotebookEdit": 25, "Bash": 60}
IGNORE_TOOLS = {"Agent", "Task", "Monitor", "TaskOutput", "ScheduleWakeup", "Skill"}


def _tail_entries(path):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        raw = f.read().decode("utf-8", errors="replace").splitlines()
    if size > TAIL_BYTES:
        raw = raw[1:]
    out = []
    for line in raw:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _blocks(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content or []


def reason_for(session, now=None):
    """Return 'ask' | 'question' | 'approval' | None for one `claude agents --json` row."""
    now = now or time.time()
    paths = glob.glob(os.path.join(PROJECTS_DIR, "*", session["sessionId"] + ".jsonl"))
    if not paths:
        return None
    path = paths[0]
    age = now - os.path.getmtime(path)
    entries = [e for e in _tail_entries(path) if e.get("type") in ("user", "assistant") and not e.get("isMeta")]
    if not entries:
        return None

    answered = set()
    pending = {}          # tool_use id -> name, for tool calls with no result yet
    last_assistant_text = ""
    last_assistant_idx = -1
    for i, e in enumerate(entries):
        for b in _blocks(e):
            t = b.get("type")
            if t == "tool_use":
                pending[b.get("id")] = b.get("name", "")
            elif t == "tool_result":
                answered.add(b.get("tool_use_id"))
            elif t == "text" and e["type"] == "assistant" and b.get("text", "").strip():
                last_assistant_text = b["text"].strip()
                last_assistant_idx = i
    open_calls = {k: v for k, v in pending.items() if k not in answered}

    if any(v == "AskUserQuestion" for v in open_calls.values()):
        return "ask"
    status = session.get("status")
    if status == "busy":
        for name in open_calls.values():
            if name in IGNORE_TOOLS:
                continue
            after = APPROVAL_AFTER.get(name)
            if after and age >= after:
                return "approval"
    elif status == "idle" and last_assistant_text and not open_calls:
        last = entries[-1]
        if last["type"] == "assistant" and last_assistant_idx == len(entries) - 1 \
                and last_assistant_text.rstrip("*_ `\"')").endswith("?") and age <= QUESTION_MAX_AGE:
            return "question"
    return None


def scan(sessions):
    """sessions: list of `claude agents --json` rows -> {name: reason} for those needing a human."""
    found = {}
    for s in sessions:
        try:
            r = reason_for(s)
        except Exception:
            r = None
        if r:
            found[s.get("name", "?")] = r
    return found


if __name__ == "__main__":
    import subprocess
    rows = json.loads(subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, timeout=20).stdout)
    for s in rows:
        print(s["name"], s["status"], reason_for(s))
