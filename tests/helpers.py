"""Shared test helpers that hide host-OS differences (POSIX mode bits, short unix-socket dirs)."""

import os
import socket
import tempfile
from pathlib import Path

import pytest

WINDOWS = os.name == "nt"


def assert_private(path: Path) -> None:
    """The file is owner-only (0600). Windows has no mode bits: its files are private through the user profile's ACL."""
    if not WINDOWS:
        assert (path.stat().st_mode & 0o777) == 0o600


def short_tmpdir() -> str:
    """A temp dir short enough for a unix socket path (macOS's default temp dir is not; /tmp does not exist on Windows)."""
    return tempfile.mkdtemp(dir=None if WINDOWS else "/tmp")

posix_only = pytest.mark.skipif(
    WINDOWS,
    reason="runs a guest-side POSIX shell script locally with fake binaries, symlinks or file ownership; "
    "a Windows host only sends it to a POSIX guest (covered on Linux/macOS hosts)",
)

unix_sockets = pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="Python on Windows has no AF_UNIX; UTM's QMP unix-socket transport only exists on macOS hosts",
)
