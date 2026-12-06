import subprocess
import sys

import pytest

from guestpilot import transfer, utm
from helpers import posix_only

pytestmark = posix_only

VM = utm.Vm("uuid-mac", "mac", "started", "apple")


@pytest.fixture
def ssh(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("GUESTPILOT_SSH_USER", "macos")
    monkeypatch.setenv("GUESTPILOT_SSH_KEY", "/fake/key")
    monkeypatch.setattr(utm, "ips", lambda vm: ["127.0.0.1", "fe80::1", "10.0.0.7"])
    monkeypatch.setattr(transfer, "transfer", lambda *a: pytest.fail("Apple transfer used HTTP"))
    fake = tmp_path / "ssh.py"
    fake.write_text('''import os, subprocess, sys, tempfile
mode = os.environ.get("FAKE_SSH_MODE", "ok")
if mode == "fail":
    sys.stderr.write("fake failure")
    sys.exit(7)
if mode == "changed-key":
    sys.stderr.write("Host key verification failed")
    sys.exit(255)
if mode == "interrupted-pull":
    os.write(1, b"partial\\x00\\xff")
    sys.exit(255)
if mode == "short":
    with tempfile.TemporaryFile() as f:
        f.write(sys.stdin.buffer.read(7))
        f.seek(0)
        sys.exit(subprocess.run(["/bin/sh", "-c", sys.argv[-1]], stdin=f).returncode)
sys.exit(subprocess.run(["/bin/sh", "-c", sys.argv[-1]]).returncode)
''')
    original_run = subprocess.run
    seen = []

    def run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        assert cmd[0] == "ssh"
        assert kwargs["timeout"] == 3600
        assert "input" not in kwargs and "text" not in kwargs
        assert "capture_output" not in kwargs
        assert hasattr(kwargs["stderr"], "fileno")
        return original_run([sys.executable, str(fake), *cmd[1:]], **kwargs)

    monkeypatch.setattr(utm.subprocess, "run", run)
    return seen


def test_binary_round_trip_and_shared_pinning(ssh, tmp_path):
    src = tmp_path / "host ' input.bin"
    payload = bytes(range(256)) * 8193
    src.write_bytes(payload)
    remote = tmp_path / "guest ' file;$(touch unsafe).bin"
    dst = tmp_path / "host ' output.bin"
    dst.write_bytes(b"old")
    backend = utm.UtmBackend()
    assert backend.transfer(VM, src, str(remote), upload=False) == len(payload)
    assert remote.read_bytes() == payload
    assert backend.transfer(VM, dst, str(remote), upload=True) == len(payload)
    assert dst.read_bytes() == payload
    for cmd, kwargs in ssh:
        assert cmd[-2] == "macos@10.0.0.7"
        for option in ("BatchMode=yes", "HostKeyAlias=utm-uuid-mac", "ClearAllForwardings=yes",
                       "StrictHostKeyChecking=accept-new", "IdentitiesOnly=yes",
                       f"UserKnownHostsFile={tmp_path / 'state' / 'known_hosts'}"):
            assert option in cmd
        assert cmd[cmd.index("-i") + 1] == "/fake/key"
    assert hasattr(ssh[0][1]["stdin"], "fileno")
    assert hasattr(ssh[1][1]["stdout"], "fileno")
    assert not list(tmp_path.glob("*.guestpilot.*"))
    assert not list(tmp_path.glob(".*.part"))
    assert not (tmp_path / "unsafe").exists()


@pytest.mark.parametrize("payload", [b"", b"\x00\xff\r\n"])
def test_relative_option_like_paths_are_literal(ssh, monkeypatch, tmp_path, payload):
    monkeypatch.chdir(tmp_path)
    src, dst = tmp_path / "source", tmp_path / "destination"
    src.write_bytes(payload)
    guest_path = "-guest ' quoted"
    assert utm.UtmBackend().transfer(VM, src, guest_path, False) == len(payload)
    assert utm.UtmBackend().transfer(VM, dst, guest_path, True) == len(payload)
    assert dst.read_bytes() == payload


@pytest.mark.parametrize("mode", ["fail", "short"])
def test_failed_push_preserves_destination_and_removes_temp(ssh, monkeypatch, tmp_path, mode):
    src, dst = tmp_path / "source", tmp_path / "guest destination"
    src.write_bytes(b"new payload" * 100)
    dst.write_bytes(b"old")
    monkeypatch.setenv("FAKE_SSH_MODE", mode)
    with pytest.raises(utm.UtmError, match="SSH transfer failed"):
        utm.UtmBackend().transfer(VM, src, str(dst), upload=False)
    assert dst.read_bytes() == b"old"
    assert not list(tmp_path.glob("*.guestpilot.*"))


@pytest.mark.parametrize("mode", ["fail", "interrupted-pull", "changed-key"])
def test_failed_pull_preserves_destination(ssh, monkeypatch, tmp_path, mode):
    dst = tmp_path / "destination"
    dst.write_bytes(b"old")
    monkeypatch.setenv("FAKE_SSH_MODE", mode)
    message = "host key.*changed" if mode == "changed-key" else "SSH transfer failed"
    with pytest.raises(utm.UtmError, match=message):
        utm.UtmBackend().transfer(VM, dst, str(tmp_path / "guest"), upload=True)
    assert dst.read_bytes() == b"old"
    assert not list(tmp_path.glob(".*.part"))


def test_pull_timeout_preserves_destination(ssh, monkeypatch, tmp_path):
    def timeout(cmd, **kwargs):
        kwargs["stdout"].write(b"partial")
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(utm.subprocess, "run", timeout)
    dst = tmp_path / "destination"
    dst.write_bytes(b"old")
    with pytest.raises(utm.UtmError, match="timed out"):
        utm.UtmBackend().transfer(VM, dst, "/guest", upload=True)
    assert dst.read_bytes() == b"old"
    assert not list(tmp_path.glob(".*.part"))


def test_qemu_keeps_http(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(transfer, "transfer", lambda *args: seen.append(args) or 42)
    local = tmp_path / "local"
    vm = utm.Vm("uuid-qemu", "qemu", "started", "qemu")
    assert utm.UtmBackend().transfer(vm, local, "/guest", True) == 42
    assert seen == [(vm.id, local, "/guest", True)]
