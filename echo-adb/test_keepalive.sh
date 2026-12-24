#!/bin/bash
# Offline test of keepalive.sh volume cap with a fake adb. Run: bash test_keepalive.sh
D=$(mktemp -d); trap 'rm -rf "$D"' EXIT
cat > $D/adb <<'F'
#!/bin/bash
echo "$@" >> "$FAKE_LOG"
case "$*" in
  devices*) printf 'List of devices attached\n192.0.2.10:5555\tdevice\n';;
  *"--set"*) echo set >> "$FAKE_SET";;
  *dumpsys*) [ "$FAKE_FAIL" = 1 ] && exit 1; echo ${FAKE_RULES:-12}; [ -n "$FAKE_VOL" ] && echo "   Current: 2 (speaker): $FAKE_VOL, 4000000 (usb_headset): 4, 40000000 (default): 5";;
esac
F
chmod +x $D/adb; fail=0
run() { : > $D/log; : > $D/set; FAKE_LOG=$D/log FAKE_SET=$D/set PATH=$D:$PATH ECHO_HOST_IP=192.0.2.20 ECHO_SERIAL_WIFI=192.0.2.10:5555 FAKE_RULES=$FAKE_RULES FAKE_VOL=$1 FAKE_FAIL=$2 ADB_BIN=$D/adb KEEPALIVE_ONCE=1 ECHO_HARD_VOLUME_CAP=8 bash "$(dirname "$0")/keepalive.sh" > $D/out 2>&1; }
chk() { [ "$2" = "$3" ] && echo "ok $1" || { echo "FAIL $1: $2 != $3"; fail=1; }; }
run 10; chk "10 -> set" "$(grep -c -- '--set 8' $D/log)" 1; grep -q "above 8" $D/out && echo "ok logged" || { echo FAIL log; fail=1; }
run 8;  chk "8 untouched" "$(grep -c -- '--set' $D/log)" 0
run 6;  chk "6 untouched" "$(grep -c -- '--set' $D/log)" 0
run 15 ; chk "15 -> set" "$(grep -c -- '--set 8' $D/log)" 1
run "" ; chk "unreadable untouched" "$(grep -c -- '--set' $D/log)" 0
run 10 1; chk "adb fail tolerated" "$(grep -c -- '--set' $D/log)" 0
FAKE_RULES=0 run 6; grep -q "re-applying" $D/out && echo "ok none -> applied" || { echo FAIL none; fail=1; }
FAKE_RULES=5 run 6; grep -q "re-applying" $D/out && echo "ok half set -> applied" || { echo FAIL half; fail=1; }
run 6; grep -q "re-applying" $D/out && { echo FAIL full; fail=1; } || echo "ok full set left alone"
exit $fail
