#!/bin/bash
# Install the whole assistant on a clean Linux, with a stand-in for the Echo, and use it: bash tests/install/run.sh ubuntu|debian|arch
#
# "The computer" is a container with systemd and the packages that docs/install.md names, and nothing else. "The Echo" is a second one with its own address.
# Needs Docker, root rights in it, about 20 GB of disk and the free ports 1883, 1884, 5100, 8123, 8443, 10201, 10300 and 10400 on this machine,
# so do not run it on the computer where your own assistant lives. ECHO_TEST_CACHE=FOLDER keeps the models between runs.
# ECHO_TEST_DOCKER_ARGS adds arguments to the computer's `docker run`, such as the address of a proxy.
set -euo pipefail
DISTRO=${1:?ubuntu, debian or arch}
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
WORK=/var/tmp/echo-install-test          # the same path inside and outside: the containers that the computer starts are started by this machine's Docker
CACHE=${ECHO_TEST_CACHE:-}
PC=echo-test-pc ECHO=echo-test-echo GUEST=echo-test-guest
LAN=10.213.77 BRIDGE=echotest0       # the home network
[ -f "$HERE/pc/$DISTRO.Dockerfile" ] || { echo "there is no $DISTRO.Dockerfile"; exit 2; }
if docker ps -q --filter label=com.docker.compose.project=echo-assistant | grep -q .; then
  echo "an Echo assistant runs on this machine already; this test would get in its way"; exit 2
fi

# The home network is a bridge of its own: Docker keeps its own networks apart from each other, which no router at home does.
network() { docker run --rm --privileged --network host --pid host echo-sim sh -euc "$1"; }
join() {        # join CONTAINER HOST-NUMBER MAC: give a container its Wi-Fi
  local pid
  pid=$(docker inspect -f '{{.State.Pid}}' "$1")
  network "ip link add echotest$2 type veth peer name wlan0 netns $pid address $3; ip link set echotest$2 master $BRIDGE up
    nsenter -t $pid -n sh -c 'ip addr add $LAN.$2/24 dev wlan0; ip link set lo up; ip link set wlan0 up; ip route replace default via $LAN.1'"
}

clean() {
  docker rm -f "$PC" "$ECHO" "$GUEST" >/dev/null 2>&1 || true
  docker ps -aq --filter label=com.docker.compose.project=echo-assistant | xargs -r docker rm -f >/dev/null
  docker network rm echo-assistant_default >/dev/null 2>&1 || true
  network "ip link delete $BRIDGE; iptables -D FORWARD -i $BRIDGE -o $BRIDGE -j ACCEPT" 2>/dev/null || true
  [ -d "$WORK" ] && docker run --rm -v "$WORK:/work" "echo-pc-$DISTRO" find /work -mindepth 1 -delete      # Home Assistant's files belong to root
  rm -rf "$WORK"
}
finish() {
  code=$?
  if [ $code != 0 ]; then
    echo "::group::logs"
    docker exec "$PC" journalctl --no-pager -n 250 _UID=1500 2>/dev/null || true
    for c in $(docker ps -a --format '{{.Names}}' --filter label=com.docker.compose.project=echo-assistant) "$ECHO"; do echo "== $c"; docker logs --tail 40 "$c" 2>&1 || true; done
    echo "::endgroup::"
  fi
  [ -n "${ECHO_TEST_KEEP:-}" ] || clean
  exit $code
}

docker build -q -t echo-sim "$HERE/echo"
docker build -q -t "echo-pc-$DISTRO" -f "$HERE/pc/$DISTRO.Dockerfile" "$HERE/pc"
clean
trap finish EXIT
mkdir -p "$WORK"/{sim,home,cache,echo-storage}
[ -z "$CACHE" ] || cp -r "$CACHE/." "$WORK/cache/"
(cd "$ROOT" && tar --exclude=.git -cf - .) | (mkdir "$WORK/echo-assistant" && tar -xf - -C "$WORK/echo-assistant")

network "ip link add $BRIDGE type bridge; ip addr add $LAN.1/24 dev $BRIDGE; ip link set $BRIDGE up
  iptables -I FORWARD -i $BRIDGE -o $BRIDGE -j ACCEPT"        # devices at home reach each other without asking the computer
echo_at() {
  docker run -d --name "$ECHO" --network none --privileged -v "$WORK/sim:/sim" -v "$WORK/echo-storage:/data/local/tmp" echo-sim >/dev/null
  join "$ECHO" "$1" 02:ec:40:00:00:09
}
echo_at 9
docker run -d --name "$GUEST" --network none echo-sim sleep infinity >/dev/null       # somebody else's phone on the same network
join "$GUEST" 20 02:ec:40:00:00:20
# a machine that still has the old control groups gets the new kind inside the container, because systemd starts with nothing else
# Its own Docker and network services stay off: with this machine's network they would rewrite this machine's firewall rules.
# shellcheck disable=SC2016
INIT='for u in docker.service docker.socket containerd.service systemd-networkd.service systemd-networkd.socket systemd-resolved.service; do ln -sf /dev/null "/etc/systemd/system/$u"; done
[ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ] || { umount -Rl /sys/fs/cgroup; mount -t cgroup2 cgroup2 /sys/fs/cgroup; }; exec /sbin/init'
# shellcheck disable=SC2086
docker run -d --name "$PC" --hostname echo-test --privileged --cgroupns=private --network host -v "$WORK:$WORK" \
  -v /var/run/docker.sock:/opt/host-docker.sock ${ECHO_TEST_DOCKER_ARGS:-} "echo-pc-$DISTRO" bash -c "$INIT" >/dev/null
root() { docker exec "$PC" "$@"; }
for _ in $(seq 30); do state=$(root systemctl is-system-running 2>/dev/null || true); [[ $state =~ running|degraded ]] && break; sleep 1; done
root bash -c "
  set -e
  useradd -u 1500 -M -d $WORK/home -s /bin/bash tester
  chown -R tester: $WORK/sim $WORK/home $WORK/cache $WORK/echo-assistant && chown tester: $WORK
  gid=\$(stat -c %g /opt/host-docker.sock); getent group \$gid >/dev/null || groupadd -g \$gid host-docker; usermod -aG \$gid tester
  printf 'L /run/docker.sock - - - - /opt/host-docker.sock\n' > /etc/tmpfiles.d/docker.conf; ln -sfn /opt/host-docker.sock /run/docker.sock
  loginctl enable-linger tester"
as_tester() { docker exec -u tester -w "$WORK/echo-assistant" -e HOME="$WORK/home" -e USER=tester -e XDG_RUNTIME_DIR=/run/user/1500 -e PATH="$WORK/home/.local/bin:/usr/local/bin:/usr/bin:/bin" "$PC" "$@"; }

as_tester sh -c 'command -v uv >/dev/null || pipx install uv >/dev/null'     # as docs/install.md says where the distribution has no package
as_tester python3 -B tests/install/scenario.py install
echo "== the computer restarts"
docker restart "$PC" >/dev/null
for _ in $(seq 30); do root test -S /run/user/1500/bus 2>/dev/null && break; sleep 1; done
as_tester python3 -B tests/install/scenario.py restarted
echo "== a new version comes out"
as_tester python3 -B tests/install/scenario.py updated
echo "== the Echo gets another address"
docker rm -f "$ECHO" >/dev/null
echo_at 44
as_tester python3 -B tests/install/scenario.py moved
as_tester python3 -B tests/install/scenario.py uninstall
[ -z "$CACHE" ] || cp -ru "$WORK/cache/." "$CACHE/"
echo "ALL STEPS PASSED on $DISTRO"
