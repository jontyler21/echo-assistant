"""Offline test for health_alert.py: fake failing healthcheck, stub HA endpoint on a local port. No real push."""
import http.server, json, os, subprocess, sys, tempfile, threading
D = tempfile.mkdtemp(); got = []; ha_up = [True]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(s):
        n = int(s.headers.get("Content-Length", 0)); b = json.loads(s.rfile.read(n))
        if not ha_up[0]:
            s.send_response(503); s.end_headers(); return
        got.append((s.path, b["message"], s.headers.get("Authorization"))); s.send_response(200); s.end_headers(); s.wfile.write(b"[]")
    def log_message(*a): pass
srv = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
fake = os.path.join(D, "fake.sh"); mode = os.path.join(D, "mode"); ns = os.path.join(D, "ns.sh"); nsout = os.path.join(D, "ns.out")
open(fake, "w").write('if [ "$(cat %s)" = fail ]; then echo "  ok    a"; echo "  FAIL  adb 1.2.3.4 online"; echo "  FAIL  other"; exit 1; fi; echo ALL PASS\n' % mode)
open(ns, "w").write('#!/bin/sh\necho "$@" >> %s\n' % nsout); os.chmod(ns, 0o755)
base = dict(os.environ, HA_ALERT_CMD="bash " + fake, HA_ALERT_STATE=D + "/state.json", HA_ALERT_LOG=D + "/log",
            HA_ALERT_URL="http://127.0.0.1:%d" % srv.server_port, HA_ALERT_TOKEN="faketoken", HA_ALERT_NOTIFYSEND=ns)
def run(m, now):
    open(mode, "w").write(m)
    return subprocess.run([sys.executable, "-I", os.path.dirname(os.path.abspath(__file__)) + "/health_alert.py"],
                          env=dict(base, HA_ALERT_NOW=str(now)), capture_output=True, text=True)
T = 1800000000; ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + name)
r = run("fail", T); check("first failure: exit code passes through (1)", r.returncode == 1)
check("first alert sent once, names check, +1 more, no token in text", len(got) == 1 and "adb 1.2.3.4 online (+1 more) failing since" in got[0][1] and "+1 more" in got[0][1] and "since" in got[0][1] and "faketoken" not in got[0][1])
check("path is notify/mobile_app_phone with bearer", got[0][0].endswith("/notify/mobile_app_phone") and got[0][2] == "Bearer faketoken")
run("fail", T + 900); run("fail", T + 3600); check("dedupe: no new push within 2 h", len(got) == 1)
run("fail", T + 7200); check("repeat after 2 h", len(got) == 2)
run("fail", T + 7200 + 900); check("no repeat right after repeat", len(got) == 2)
run("ok", T + 9000); check("recovery sent once", len(got) == 3 and "recovered" in got[2][1])
run("ok", T + 9900); check("no second recovery", len(got) == 3)
ha_up[0] = False; run("fail", T + 20000)
check("HA down: no push, notify-send fallback called, log line", len(got) == 3 and os.path.exists(nsout) and "FALLBACK" in open(D + "/log").read())
n = len(open(nsout).read().splitlines()); run("fail", T + 20900)
check("HA down: still deduped", len(open(nsout).read().splitlines()) == n)
print("ALL PASS" if ok else "FAILURES"); sys.exit(0 if ok else 1)
