FROM ubuntu:26.04
RUN apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
  systemd systemd-sysv dbus-user-session libpam-systemd iproute2 ca-certificates tzdata python3 \
  docker-cli docker-compose-v2 adb bubblewrap curl git ffmpeg imagemagick openssl qrencode libspeexdsp1 clang lld pipx >/dev/null
