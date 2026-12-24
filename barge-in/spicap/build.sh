#!/bin/bash
# Build the static ARM spicap (no libc). Uses the host clang and ld.lld (package lld, or the one in a Rust toolchain).
set -e
cd "$(dirname "$0")"
LLD=${LLD:-$(command -v ld.lld || command -v rust-lld || ls "$HOME"/.rustup/toolchains/*/lib/rustlib/*/bin/rust-lld 2>/dev/null | head -1)}
[ -n "$LLD" ] || { echo "ld.lld is needed (package lld)"; exit 1; }
case "$LLD" in *rust-lld) set -- -flavor gnu;; *) set --;; esac
clang --target=armv7a-linux-eabi -mfloat-abi=soft -marm -Os -ffreestanding -fno-builtin -nostdlib -static -fno-stack-protector -c spicap.c -o spicap.o
"$LLD" "$@" -static -e _start spicap.o -o spicap
sha256sum spicap
