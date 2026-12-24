#!/usr/bin/env python3
"""Echo health alert wrapper. Runs the health check (setup/echo_setup.py doctor), passes its output through, and pushes ONE phone alert
via Home Assistant notify.mobile_app_phone on failure (first failure, again after 2 h, one recovery).
HA unreachable -> notify-send + a line in the log. Message is only: "Echo health: <check> failing since HH:MM".
Env overrides (tests): HA_ALERT_CMD, HA_ALERT_STATE, HA_ALERT_LOG, HA_ALERT_URL, HA_ALERT_SERVICE, HA_ALERT_NOW,
HA_ALERT_NOTIFYSEND, HA_ALERT_TOKEN (else read HA_TOKEN from ~/.config/echo-listener/env; never printed)."""
import json, os, re, shlex, subprocess, sys, time, urllib.request

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CMD = os.environ.get("HA_ALERT_CMD") or "%s -I %s doctor" % (shlex.quote(sys.executable), shlex.quote(os.path.join(ROOT, "setup", "echo_setup.py")))
STATE = os.environ.get("HA_ALERT_STATE", HOME + "/.local/state/echo-health-alert.json")
LOG = os.environ.get("HA_ALERT_LOG", HOME + "/.local/state/echo-health-alert.log")
URL = os.environ.get("HA_ALERT_URL", "http://127.0.0.1:8123")
SERVICE = os.environ.get("HA_ALERT_SERVICE", "mobile_app_phone")
NOTIFYSEND = os.environ.get("HA_ALERT_NOTIFYSEND", "notify-send")
REPEAT = 7200

def now():
    return float(os.environ.get("HA_ALERT_NOW") or time.time())

def hhmm(t):
    return time.strftime("%H:%M", time.localtime(t))

def token():
    t = os.environ.get("HA_ALERT_TOKEN")
    if t:
        return t
    try:
        for line in open(os.path.expanduser(os.environ.get("ECHO_ENV_FILE", "~/.config/echo-listener/env"))):
            if line.startswith("HA_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""

def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now())), msg))
    except OSError:
        pass

def send(msg):
    """Return 'ha' if HA accepted it, else 'local' after the fallback."""
    try:
        req = urllib.request.Request(URL + "/api/services/notify/" + SERVICE,
                                     data=json.dumps({"title": "Echo health", "message": msg}).encode(),
                                     headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            if 200 <= r.status < 300:
                log("push ok: " + msg)
                return "ha"
    except Exception as e:
        log("HA push failed (%s)" % type(e).__name__)
    log("FALLBACK (HA unreachable): " + msg)
    try:
        subprocess.run([NOTIFYSEND, "-u", "critical", "Echo health", msg], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    return "local"

def load():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}

def save(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(s, open(tmp, "w"))
    os.replace(tmp, STATE)

def main():
    p = subprocess.run(CMD, shell=True, capture_output=True, text=True)
    sys.stdout.write(p.stdout); sys.stderr.write(p.stderr)
    fails = [m.group(1).strip() for m in re.finditer(r"^\s*FAIL\s+(.*)$", p.stdout, re.M)]
    if p.returncode != 0 and not fails:
        fails = ["health check script"]
    st = load(); t = now()
    if fails:
        name = re.sub(r"\s*\(.*", "", fails[0])[:60]
        extra = " (+%d more)" % (len(fails) - 1) if len(fails) > 1 else ""
        if not st.get("active"):
            st = {"active": True, "since": t, "last_alert": t}
        elif t - st.get("last_alert", 0) >= REPEAT:
            st["last_alert"] = t
        else:
            save(st); return p.returncode
        send("Echo health: %s%s failing since %s" % (name, extra, hhmm(st["since"])))
        save(st)
    elif st.get("active"):
        send("Echo health: recovered (was failing since %s)" % hhmm(st["since"]))
        save({})
    return p.returncode

if __name__ == "__main__":
    sys.exit(main())
