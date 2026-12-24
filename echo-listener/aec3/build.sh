#!/bin/bash
# Build libaec3shim.so against the Arch package webrtc-audio-processing-1 (official repo, already installed).
set -e
cd "$(dirname "$0")"
g++ -O2 -fPIC -shared -std=c++17 aec3_shim.cc -o libaec3shim.so $(pkg-config --cflags --libs webrtc-audio-processing-1)
ls -l libaec3shim.so
