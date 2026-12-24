#!/bin/bash
# Keep network adb to the Echo connected, and keep its lockdown firewall applied.
# Every 20 s: reconnect if adb shows the Echo offline; then check that the lockdown rules exist on the Echo
# (they live in its kernel only and vanish on every reboot or power-off) and re-apply them when missing.
# The normal lockdown mode is idempotent and safe over network adb. Two cheap adb calls per cycle (the volume read rides the iptables call).
W=${ECHO_ADB_SERIAL:-${ECHO_SERIAL_WIFI:?set ECHO_SERIAL_WIFI}}
ADB=${ADB_BIN:-adb}
CAP=${ECHO_HARD_VOLUME_CAP:-8}     # hard ceiling for the media stream index (wake word is only reliable up to 8)
CYCLE=${KEEPALIVE_CYCLE:-20}
LOCK=$(cd "$(dirname "$0")/.." && pwd)/lan-hardening/echo-lockdown.sh
up() { $ADB devices 2>/dev/null | grep -q "^${W//./\\.}[[:space:]]device"; }
lastmsg=""
say() { [ "$1" != "$lastmsg" ] && echo "$(date +%T) $1"; lastmsg="$1"; }
while true; do
  up || $ADB connect "$W" >/dev/null 2>&1
  if up; then
    # one adb call: line 1 = lockdown rule count, line 2 = media (STREAM_MUSIC) speaker index
    out=$(timeout 10 $ADB -s "$W" shell "{ iptables -S INPUT; ip6tables -S INPUT | sed s/^/6/; } 2>/dev/null | grep -E -- '--dport (2971|5555|4444|8554|8000|3702) .*DROP' | sort -u | wc -l; dumpsys audio 2>/dev/null | grep -A8 '^- STREAM_MUSIC' | grep -i current" 2>/dev/null | tr -d '\r')
    n=$(printf '%s\n' "$out" | head -1)
    vol=$(printf '%s\n' "$out" | sed -n 's/.*(speaker): \([0-9][0-9]*\).*/\1/p' | head -1)
    # hard volume cap: only ever pull DOWN from above the cap; lower values are left alone
    if [ -n "$vol" ] && [ "$vol" -gt "$CAP" ] 2>/dev/null; then
      if timeout 10 $ADB -s "$W" shell "cmd media_session volume --stream 3 --set $CAP" >/dev/null 2>&1; then
        echo "$(date +%T) volume cap: media index $vol above $CAP, set back to $CAP"
      else
        echo "$(date +%T) volume cap: media index $vol above $CAP, set FAILED"
      fi
    fi
    if [ "${n:-12}" -lt 12 ] 2>/dev/null; then      # 6 ports, IPv4 and IPv6; a half-applied set counts as missing
      say "lockdown rules missing on the Echo ($n of 12; reboot?): re-applying"
      sleep 3
      ECHO_SERIAL=$W timeout 60 bash "$LOCK" >/dev/null 2>&1 && say "lockdown applied" || say "lockdown FAILED"
    elif [ -z "$n" ]; then
      say "Echo reachable, but its rules could not be read"
    else
      say "Echo reachable, lockdown in place ($n of 12 rules)"
    fi
  else
    say "Echo not reachable on network adb"
  fi
  [ -n "$KEEPALIVE_ONCE" ] && exit 0
  sleep "$CYCLE"
done
