FROM archlinux:base
RUN pacman -Syu --noconfirm --needed iproute2 python \
  docker docker-compose android-tools bubblewrap curl ffmpeg imagemagick openssl qrencode speexdsp uv clang lld >/dev/null && pacman -Scc --noconfirm >/dev/null
