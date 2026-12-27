import subprocess, sys
from pathlib import Path
sys.path[:0] = ["setup", "echo-listener", "tests/talk"]
import local_model as M
f = Path.home() / "llm"; m = M.BY_ID["gemma-4-e2b"]; M.fetch_runtime(f, print); M.fetch(m.source, m.sha256, m.size, f / f"{m.id}.gguf", print)
with M.Server(f, M.Pick(m, "none", "x"), M.threads(M.machine())) as s:
    subprocess.run([sys.executable, "tests/talk/measure.py", str(s.port), "--held-back"], check=True)
import measure as T
for half in ("practice", "held_back"):
    ex, _ = T.own_lines(half); rows = T.public_lines(half, ex)
    print(half, {k: sum(r[0] == k for r in rows) for k in ("MASSIVE", "DailyDialog", "Switchboard")}, rows[0][2], "|", rows[-1][2], flush=True)
