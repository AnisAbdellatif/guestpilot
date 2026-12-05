#!/usr/bin/env python3
"""Validate the complete installer set before writing checksums (after signing)."""
import hashlib
from pathlib import Path
import sys

BINARIES = (
    "guestpilot-agent-arm64.exe",
    "guestpilot-agent-x64.exe",
    "guestpilot-agent-linux-arm64",
    "guestpilot-agent-linux-x64",
    "guestpilot-agent-macos-arm64",
    "guestpilot-agent-macos-x64",
)


def manifest(directory: Path) -> None:
    found = {p.name for p in directory.iterdir()}
    if found != set(BINARIES):
        raise ValueError(f"invalid release set: missing={sorted(set(BINARIES) - found)}, extra={sorted(found - set(BINARIES))}")
    lines = []
    for name in BINARIES:
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"not a nonempty regular binary: {name}")
        with path.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        lines.append(f"{digest}  {name}\n")
    (directory / "SHA256SUMS").write_text("".join(lines))


if __name__ == "__main__":
    manifest(Path(sys.argv[1]))
