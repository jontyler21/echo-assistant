#!/bin/bash
# WallPanel has to look like the app in front: the assistant asks for its process by name and for the top-app group.
set -eu
mkdir -p /dev/cpuset/top-app /sim/say /sim/heard
(exec -a xyz.wallpanel.app python3 /opt/echo/wallpanel.py) &
echo $! > /dev/cpuset/top-app/cgroup.procs
exec python3 /opt/echo/adbd.py
