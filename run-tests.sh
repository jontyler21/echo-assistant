#!/bin/bash
# Run every offline test in a sandbox: no network, an empty home folder, and stand-ins for adb, docker and systemctl.
# The repository is copied first, so tests never write into it. Exit 0 = all passed.
set -u
SRC=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/echo-tests.XXXXXX") || exit 2
trap '[ -n "$WORK" ] && find "$WORK" -mindepth 1 -delete; rmdir "$WORK" 2>/dev/null' EXIT
command -v bwrap >/dev/null || { echo "bubblewrap (bwrap) is needed"; exit 2; }
(cd "$SRC" && tar --exclude=.git --exclude=.venv -cf - .) | tar -xf - -C "$WORK"
mkdir -p "$WORK/.fake"
for b in adb docker systemctl mosquitto_pub tailscale; do
  printf '#!/bin/sh\necho "blocked in tests: %s" >&2\nexit 127\n' "$b" > "$WORK/.fake/$b"; chmod +x "$WORK/.fake/$b"
done
links=(); for l in bin lib lib64 sbin; do [ -L /$l ] && links+=(--symlink "$(readlink /$l)" /$l) || { [ -d /$l ] && links+=(--ro-bind /$l /$l); }; done
bwrap --ro-bind /usr /usr "${links[@]}" --ro-bind /etc /etc --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run \
  --bind "$WORK" /opt/echo-assistant --dir /home/echo --setenv HOME /home/echo --setenv USER tester \
  --setenv PATH /opt/echo-assistant/.fake:/usr/bin:/bin --unshare-net --unshare-pid --die-with-parent --chdir /opt/echo-assistant \
  bash -c '
fail=0; n=0
# needs the wyoming-openwakeword image, see the comment at the top of that file
skip="./echo-ops/containers/wake-patch/test_handler_patch.py"
real_cli="./tests/test_leak_real_cli.py"      # needs the real Claude program: run it by hand, see its first lines
for t in $(find . -name "test_*.py" -not -path "./.git/*" | sort) ./phone-remote/selftest.py; do
  { [ "$t" = "$skip" ] || [ "$t" = "$real_cli" ]; } && { echo "skip $t"; continue; }
  n=$((n+1)); out=$(cd "$(dirname "$t")" && timeout 200 python3 -E -s "$(basename "$t")" 2>&1); rc=$?
  if [ $rc = 0 ]; then echo "ok   $t $(echo "$out" | grep -oE "Ran [0-9]+ tests?" | tail -1)"
  else fail=$((fail+1)); echo "FAIL $t"; echo "$out" | tail -40; fi
done
n=$((n+1)); if out=$(bash echo-adb/test_keepalive.sh 2>&1); then echo "ok   echo-adb/test_keepalive.sh"; else fail=$((fail+1)); echo "FAIL echo-adb/test_keepalive.sh"; echo "$out"; fi
echo "$n files, $fail failed"; [ $fail = 0 ]'
