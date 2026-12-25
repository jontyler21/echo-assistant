import datetime as dt, sys, time
from pathlib import Path
sys.path.insert(0, "setup")
import local_model as M
f = Path("/tmp/llm"); say = lambda *a: print(*a, flush=True)
M.fetch_runtime(f, say); m = M.BY_ID["gemma-4-e2b"]; M.fetch(m.source, m.sha256, m.size, f / f"{m.id}.gguf", say)
mach = M.machine(); b = M.brain(); now = dt.datetime(2026, 12, 25, 18, 32)
def u(*p): return [{"role": r, "content": c} for r, c in p]
early = u(("user", "Set a timer for ten minutes."), ("assistant", "10 minute timer set for 10 minutes."), ("user", "leave a note that the plumber is coming on Friday."), ("assistant", "Saved: the plumber is coming on Friday."))
S = "set a timer for the rice for {} and one for the eggs for {}."
with M.Server(f, M.Pick(m, "none", "x"), M.threads(mach)) as s:
    M.warm(s.port)
    n = 0
    for hist in ([], early):
        for facts in (["no timers"], ["timers: 10 minute timer 6 minutes left"], ["timers: 10 minute timer 6 minutes left, rice 19 minutes left, eggs 6 minutes left"]):
            for x, y in (("twenty minutes", "seven minutes"), ("20 minutes", "7 minutes"), ("fifteen minutes", "seven minutes"), ("half an hour", "ninety seconds"), ("an hour and a half", "twelve minutes")):
                t0 = time.time()
                try: r = b.decide(lambda q: M.post(s.port, q, 60), S.format(x, y), hist, now, [b.OPEN_MIC, *facts, "no music"])
                except Exception as e: r = repr(e)
                say(f"{time.time()-t0:4.1f} hist={bool(hist)} {len(facts[0])} {x} / {y} -> {r}")
    for x in ("ten minutes", "7 minutes", "twenty five minutes", "an hour and twenty minutes", "45 seconds", "3 and a half minutes", "two hours"):
        r = b.decide(lambda q: M.post(s.port, q, 60), f"set a timer for {x}", [], now, [b.OPEN_MIC, "no timers", "no music"]); say(f"{x} -> {r}")
