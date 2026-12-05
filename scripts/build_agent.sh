#!/bin/sh
# Builds the guest agents (Windows via cargo-xwin, Linux static musl) into src/guestpilot/bin/.
# No argument builds all six on a capable Mac; CI builds each target family on its own OS.
set -eu
family=${1:-all}
case "$family" in all|linux-windows|macos) ;; *) printf 'usage: %s [all|linux-windows|macos]\n' "$0" >&2; exit 2 ;; esac
if [ "$family" != linux-windows ] && [ "$(uname -s)" != Darwin ]; then
  printf 'macOS targets require a Mac; use linux-windows on Linux\n' >&2
  exit 1
fi
cd "$(dirname "$0")/../agent"
if command -v brew >/dev/null 2>&1; then
  for p in llvm lld; do
    d="$(brew --prefix $p 2>/dev/null || true)/bin"
    [ -d "$d" ] && PATH="$d:$PATH"
  done
fi
export PATH
export CARGO_TARGET_DIR="$PWD/target"  # a global build.target-dir would hide the output
mkdir -p ../src/guestpilot/bin
if [ "$family" != macos ]; then
rustup target add aarch64-pc-windows-msvc x86_64-pc-windows-msvc aarch64-unknown-linux-musl x86_64-unknown-linux-musl
for pair in aarch64:arm64 x86_64:x64; do
  arch="${pair%%:*}"; name="${pair##*:}"
  # ring forces plain clang on aarch64-pc-windows-msvc; clang-cl-style flags (/imsvc) break it
  cargo xwin build --release --locked --cross-compiler clang --target "$arch-pc-windows-msvc"
  cp "target/$arch-pc-windows-msvc/release/guestpilot-agent.exe" "../src/guestpilot/bin/guestpilot-agent-$name.exe"
done
# Linux guests: static musl, linked with rust-lld (no cross gcc needed)
if command -v llvm-ar >/dev/null 2>&1; then
  export AR_aarch64_unknown_linux_musl=llvm-ar AR_x86_64_unknown_linux_musl=llvm-ar
fi
CC_aarch64_unknown_linux_musl=clang CC_x86_64_unknown_linux_musl=clang \
  CFLAGS_x86_64_unknown_linux_musl="-nostdlibinc -DRING_CORE_NOSTDLIBINC=1 -ffreestanding" \
  CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld \
  cargo build --release --locked --target aarch64-unknown-linux-musl --target x86_64-unknown-linux-musl
cp target/aarch64-unknown-linux-musl/release/guestpilot-agent ../src/guestpilot/bin/guestpilot-agent-linux-arm64
cp target/x86_64-unknown-linux-musl/release/guestpilot-agent ../src/guestpilot/bin/guestpilot-agent-linux-x64
fi
# macOS guests (Apple Virtualization is arm64 only, but Intel Macs run x64): native cargo, needs the Xcode command line tools
if [ "$family" != linux-windows ]; then
rustup target add aarch64-apple-darwin x86_64-apple-darwin
cargo build --release --locked --target aarch64-apple-darwin --target x86_64-apple-darwin
cp target/aarch64-apple-darwin/release/guestpilot-agent ../src/guestpilot/bin/guestpilot-agent-macos-arm64
cp target/x86_64-apple-darwin/release/guestpilot-agent ../src/guestpilot/bin/guestpilot-agent-macos-x64
# Developer ID signature + notarization (once: xcrun notarytool store-credentials guestpilot ...). Skipped without the
# identity, then the guest signs with its own self-signed identity. A bare binary cannot be stapled.
if id=$(security find-identity -v -p codesigning | sed -n 's/.*"\(Developer ID Application:[^"]*\)".*/\1/p' | head -1) && [ -n "$id" ]; then
  z=$(mktemp -d)
  for n in arm64 x64; do
    f="../src/guestpilot/bin/guestpilot-agent-macos-$n"
    codesign --force --options runtime --timestamp -s "$id" "$f"
    cp "$f" "$z/guestpilot-agent-macos-$n"
  done
  (cd "$z" && zip -q h.zip guestpilot-agent-macos-*) && xcrun notarytool submit "$z/h.zip" --keychain-profile guestpilot --wait
  rm -rf "$z"
fi
fi
ls -l ../src/guestpilot/bin
