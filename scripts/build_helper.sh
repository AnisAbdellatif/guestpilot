#!/bin/sh
# Builds the guest helpers (Windows via cargo-xwin, Linux static musl) into src/utm_mcp/bin/.
# Runs on macOS and Linux; brew's llvm/lld are used only when present.
set -eu
cd "$(dirname "$0")/../helper"
if command -v brew >/dev/null 2>&1; then
  for p in llvm lld; do
    d="$(brew --prefix $p 2>/dev/null || true)/bin"
    [ -d "$d" ] && PATH="$d:$PATH"
  done
fi
export PATH
export CARGO_TARGET_DIR="$PWD/target"  # a global build.target-dir would hide the output
mkdir -p ../src/utm_mcp/bin
for pair in aarch64:arm64 x86_64:x64; do
  arch="${pair%%:*}"; name="${pair##*:}"
  # ring forces plain clang on aarch64-pc-windows-msvc; clang-cl-style flags (/imsvc) break it
  cargo xwin build --release --locked --cross-compiler clang --target "$arch-pc-windows-msvc"
  cp "target/$arch-pc-windows-msvc/release/utm-helper.exe" "../src/utm_mcp/bin/utm-helper-$name.exe"
done
# Linux guests: static musl, linked with rust-lld (no cross gcc needed)
if command -v llvm-ar >/dev/null 2>&1; then
  export AR_aarch64_unknown_linux_musl=llvm-ar AR_x86_64_unknown_linux_musl=llvm-ar
fi
CC_aarch64_unknown_linux_musl=clang CC_x86_64_unknown_linux_musl=clang \
  CFLAGS_x86_64_unknown_linux_musl="-nostdlibinc -DRING_CORE_NOSTDLIBINC=1 -ffreestanding" \
  CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld \
  cargo build --release --locked --target aarch64-unknown-linux-musl --target x86_64-unknown-linux-musl
cp target/aarch64-unknown-linux-musl/release/utm-helper ../src/utm_mcp/bin/utm-helper-linux-arm64
cp target/x86_64-unknown-linux-musl/release/utm-helper ../src/utm_mcp/bin/utm-helper-linux-x64
# macOS guests (Apple Virtualization is arm64 only, but Intel Macs run x64): native cargo, needs the Xcode command line tools
cargo build --release --locked --target aarch64-apple-darwin --target x86_64-apple-darwin
cp target/aarch64-apple-darwin/release/utm-helper ../src/utm_mcp/bin/utm-helper-macos-arm64
cp target/x86_64-apple-darwin/release/utm-helper ../src/utm_mcp/bin/utm-helper-macos-x64
# Developer ID signature + notarization (once: xcrun notarytool store-credentials utm-mcp ...). Skipped without the
# identity, then the guest signs with its own self-signed identity. A bare binary cannot be stapled.
if id=$(security find-identity -v -p codesigning | sed -n 's/.*"\(Developer ID Application:[^"]*\)".*/\1/p' | head -1) && [ -n "$id" ]; then
  z=$(mktemp -d)
  for n in arm64 x64; do
    f="../src/utm_mcp/bin/utm-helper-macos-$n"
    codesign --force --options runtime --timestamp -s "$id" "$f"
    cp "$f" "$z/utm-helper-macos-$n"
  done
  (cd "$z" && zip -q h.zip utm-helper-macos-*) && xcrun notarytool submit "$z/h.zip" --keychain-profile utm-mcp --wait
  rm -rf "$z"
fi
ls -l ../src/utm_mcp/bin
