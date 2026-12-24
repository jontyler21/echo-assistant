#!/bin/bash
# Echo Show 5: let only this computer reach the Echo's listening services over Wi-Fi:
#   2971/tcp  WallPanel camera/HTTP server (unauthenticated live MJPEG)
#   5555/tcp  network adb (root shell)
#   4444/tcp  Android IP Camera web UI / MJPEG (auth off; host-only)
#   8554/tcp  Android IP Camera RTSP H.264 stream (auth off; host-only)
#   8000/tcp  Android IP Camera ONVIF service (runs whenever RTSP is on)
#   3702/udp  Android IP Camera ONVIF WS-Discovery
# IPv6 to all of them is dropped. USB adb is unaffected. Run as the owner (no sudo):  bash echo-lockdown.sh
# Rules live in the Echo's kernel only: they are lost on reboot, so rerun after one.
# Undo: bash echo-lockdown.sh --undo
set -euo pipefail
# adb serial: ECHO_SERIAL if set, else USB when attached, else network adb (ECHO_SERIAL_WIFI)
HOST=${ECHO_HOST_IP:?this computer address is not set; setup writes it to echo.env}
USBS=${ECHO_SERIAL_USB:-none}
S=${ECHO_SERIAL:-}
if [ -z "$S" ]; then
  if adb devices | grep -q "^$USBS[[:space:]]device"; then S=$USBS; else S=${ECHO_SERIAL_WIFI:?set ECHO_SERIAL_WIFI}; fi
fi
UNDO=0; [ "${1:-}" = "--undo" ] && UNDO=1
if [ $UNDO = 1 ] && [ "$S" != "$USBS" ]; then
  echo "refusing --undo over network adb: removing the 5555 rule can cut the connection. Use USB adb." >&2; exit 2
fi
# Idempotent: add a rule only if it is missing (-C), remove every copy on --undo.
rule() {  # rule <iptables|ip6tables> <rule spec...>
  local t=$1; shift
  if [ $UNDO = 1 ]; then
    adb -s $S shell "while $t -C INPUT $* 2>/dev/null; do $t -D INPUT $*; done"
  else
    adb -s $S shell "$t -C INPUT $* 2>/dev/null || $t -I INPUT $*"
  fi
}
for p in 2971 5555 4444 8554 8000; do
  rule iptables -i wlan0 -p tcp --dport $p ! -s $HOST -j DROP
  rule ip6tables -i wlan0 -p tcp --dport $p -j DROP
done
rule iptables -i wlan0 -p udp --dport 3702 ! -s $HOST -j DROP
rule ip6tables -i wlan0 -p udp --dport 3702 -j DROP
adb -s $S shell 'iptables -S INPUT | grep -E "2971|5555|4444|8554|8000|3702"; ip6tables -S INPUT | grep -E "2971|5555|4444|8554|8000|3702"' || echo "(no rules)"
