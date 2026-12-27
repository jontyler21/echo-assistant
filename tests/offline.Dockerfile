# What run-tests.sh needs, for GitHub: docker build -t offline-tests -f tests/offline.Dockerfile tests
FROM ubuntu:26.04
RUN apt-get update -q && apt-get install -y -q --no-install-recommends \
  python3 python3-aiohttp python3-numpy python3-pil python3-yaml bubblewrap imagemagick openssl iproute2 git curl tzdata libspeexdsp1 shellcheck nodejs >/dev/null \
  && useradd -m tester
