#!/bin/sh
# Cross-builds the Windows guest helper from macOS and copies it into the Python package.
set -eu
cd "$(dirname "$0")/../helper"
for p in llvm lld; do
  d="$(brew --prefix $p 2>/dev/null || true)/bin"
  [ -d "$d" ] && PATH="$d:$PATH"
done
export PATH
export CARGO_TARGET_DIR="$PWD/target"  # a global build.target-dir would hide the output
mkdir -p ../src/utm_mcp/bin
for pair in aarch64:arm64 x86_64:x64; do
  arch="${pair%%:*}"; name="${pair##*:}"
  cargo xwin build --release --target "$arch-pc-windows-msvc"
  cp "target/$arch-pc-windows-msvc/release/utm-helper.exe" "../src/utm_mcp/bin/utm-helper-$name.exe"
done
ls -l ../src/utm_mcp/bin
