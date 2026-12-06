import asyncio
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from guestpilot import guest, ops, transfer, utm
from helpers import posix_only


def _raw_http(url: str, raw_request: bytes) -> int:
    parts = urllib.parse.urlsplit(url)
    with socket.create_connection((parts.hostname, parts.port), timeout=5) as s:
        s.sendall(raw_request)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while data := s.recv(4096):
            chunks.append(data)
    status_line = b"".join(chunks).split(b"\r\n", 1)[0]
    return int(status_line.split(b" ", 2)[1])


def test_put_rejects_bad_or_missing_content_length_and_short_body(tmp_path):
    for header, expected, preexist in [
        ("", 411, False),
        ("Content-Length: -1\r\n", 400, False),
        ("Content-Length: abc\r\n", 400, True),
        ("Content-Length: ²\r\n", 400, False),
        ("Content-Length: 5\r\nContent-Length: 10\r\n", 400, False),
    ]:
        dst = tmp_path / "dst.bin"
        dst.unlink(missing_ok=True)
        if preexist:
            dst.write_bytes(b"")
        statuses = []

        def run_bad(url):
            path = urllib.parse.urlsplit(url).path
            req = f"PUT {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{header}\r\nbody".encode()
            statuses.append(_raw_http(url, req))

        transfer.serve_once("127.0.0.1", dst, True, run_bad)
        assert statuses == [expected]
        if preexist:
            assert dst.read_bytes() == b""
        else:
            assert not dst.exists()

    short_dst = tmp_path / "short.bin"
    short_statuses = []

    def run_short(url):
        path = urllib.parse.urlsplit(url).path
        req = f"PUT {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 10\r\n\r\nabc".encode()
        short_statuses.append(_raw_http(url, req))

    transfer.serve_once("127.0.0.1", short_dst, True, run_short)
    assert short_statuses == [400]


def test_serve_once_is_single_use_for_get_and_put(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"hello")

    def get_twice(url):
        with pytest.raises(urllib.error.HTTPError) as wrong:
            urllib.request.urlopen(url.rsplit("/", 1)[0] + "/wrong")
        assert wrong.value.code == 404
        assert urllib.request.urlopen(url).read() == b"hello"
        with pytest.raises(urllib.error.HTTPError) as second:
            urllib.request.urlopen(url)
        assert second.value.code == 410

    transfer.serve_once("127.0.0.1", src, False, get_twice)

    dst = tmp_path / "dst.bin"

    def put_twice(url):
        r1 = urllib.request.urlopen(urllib.request.Request(url, data=b"first", method="PUT"))
        assert r1.status == 201
        with pytest.raises(urllib.error.HTTPError) as second:
            urllib.request.urlopen(urllib.request.Request(url, data=b"second", method="PUT"))
        assert second.value.code == 410

    res = transfer.serve_once("127.0.0.1", dst, True, put_twice)
    assert res.claimed and res.complete and res.part is not None
    assert not dst.exists()
    assert res.part.read_bytes() == b"first"
    res.part.unlink()


def test_serve_once_closes_idle_connections_on_exit(tmp_path):
    dst = tmp_path / "idle.bin"
    sockets = []

    def open_idle(url):
        parts = urllib.parse.urlsplit(url)
        idle = socket.create_connection((parts.hostname, parts.port), timeout=5)
        partial = socket.create_connection((parts.hostname, parts.port), timeout=5)
        partial.sendall(f"PUT {parts.path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 100\r\n\r\nabc".encode())
        sockets.extend([idle, partial])

    try:
        t0 = time.monotonic()
        transfer.serve_once("127.0.0.1", dst, True, open_idle)
        for sock in sockets:
            sock.settimeout(2.0)
            try:
                assert sock.recv(1024) == b""
            except OSError:
                pass
        assert time.monotonic() - t0 < 5.0
    finally:
        for sock in sockets:
            sock.close()


def test_capped_limits_output_returns_exit_code_and_enforces_timeout():
    r_big = utm._capped([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(3000000))"], 10)
    assert r_big.exit_code is None
    assert not r_big.timed_out
    assert len(r_big.stdout) <= (1 << 20)
    assert "truncated" in r_big.stderr

    r_ok = utm._capped([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hi\\n'); sys.exit(3)"], 10)
    assert (r_ok.exit_code, r_ok.stdout, r_ok.stderr, r_ok.timed_out) == (3, "hi\n", "", False)

    t0 = time.monotonic()
    r_to = utm._capped([sys.executable, "-c", "import time; time.sleep(5)"], 0.5)
    assert r_to.exit_code is None
    assert r_to.timed_out
    assert "timeout" in r_to.stderr
    assert time.monotonic() - t0 < 3.0


def test_ssh_disables_forwarding_and_keeps_host_key_options(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "alice")
    monkeypatch.delenv("UTM_MCP_SSH_KEY", raising=False)
    monkeypatch.delenv("GUESTPILOT_SSH_KEY", raising=False)
    monkeypatch.setattr(utm, "ips", lambda vm: ["10.0.0.9"])
    seen = {}

    def capped(cmd, timeout, input=None):
        seen["cmd"] = cmd
        return utm.ExecResult(0, "ok\n", "", False)

    monkeypatch.setattr(utm, "_capped", capped)
    r = utm._ssh("vm", ["echo", "hi"], 10)
    assert r.exit_code == 0
    cmd = seen["cmd"]
    assert "-a" in cmd and "-x" in cmd
    assert any(cmd[i : i + 2] == ["-o", "ClearAllForwardings=yes"] for i in range(len(cmd) - 1))
    assert "StrictHostKeyChecking=accept-new" in cmd
    assert "HostKeyAlias=utm-vm" in cmd
    assert f"UserKnownHostsFile={tmp_path / 'known_hosts'}" in cmd


@posix_only
def test_curl_argv_posix_shape_and_non_root_exec(tmp_path):
    argv_get = transfer.curl_argv("/tmp/out", False)
    assert argv_get[:2] == ["/bin/sh", "-c"]
    assert argv_get[3:] == ["sh", "/tmp/out", "-o"]

    argv_put = transfer.curl_argv("/tmp/in", True)
    assert argv_put[3:] == ["sh", "/tmp/in", "-T"]

    fake_curl = tmp_path / "curl"
    fake_curl.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    fake_curl.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}

    if os.geteuid() != 0:
        res_get = subprocess.run(argv_get, env=env, capture_output=True, text=True, check=True)
        assert res_get.stdout.splitlines() == ["-sSf", "-K", "-", "-o", "/tmp/out"]
        res_put = subprocess.run(argv_put, env=env, capture_output=True, text=True, check=True)
        assert res_put.stdout.splitlines() == ["-sSf", "-K", "-", "-T", "/tmp/in"]


@posix_only
def test_curl_argv_posix_root_refuses_relative_and_user_symlinks(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "id").write_text("#!/bin/sh\necho 0\n")
    (bin_dir / "stat").write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "follow = '-L' in sys.argv\n"
        "fmt = sys.argv[sys.argv.index('-c') + 1]\n"
        "st = (os.stat if follow else os.lstat)(sys.argv[-1])\n"
        "print(f'{st.st_uid}:{st.st_gid}' if fmt == '%u:%g' else st.st_uid)\n"
    )
    (bin_dir / "setpriv").write_text("#!/bin/sh\nprintf 'setpriv:%s\\n' \"$*\"\n")
    for name in ("id", "stat", "setpriv"):
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    rel = subprocess.run(transfer.curl_argv("rel/file", False), env=env, capture_output=True, text=True)
    assert rel.returncode == 64

    target = tmp_path / "real.txt"
    target.write_text("x")
    link = tmp_path / "sym"
    link.symlink_to(target)
    if os.geteuid() != 0:
        sym = subprocess.run(transfer.curl_argv(str(link), False), env=env, capture_output=True, text=True)
        assert sym.returncode == 65
        dropped = subprocess.run(
            transfer.curl_argv(str(target), False), env=env, capture_output=True, text=True, check=True
        )
        assert f"--reuid={os.geteuid()}" in dropped.stdout


@posix_only
def test_vm_tail_apple_backend_caps_output_in_guest(monkeypatch, tmp_path):
    big = tmp_path / "-n; huge.log"
    big.write_bytes(b"line\n" * 300_000)

    monkeypatch.setattr(guest, "is_mac", lambda vm: True)
    monkeypatch.setattr(utm, "execute", lambda vm, argv, timeout=60: utm._capped(argv, timeout))

    out = asyncio.run(ops.vm_tail("vm", str(big), 100_000))
    assert len(out.encode()) <= ops.MAX_TAIL_BYTES
    assert out.endswith("line\n")

    with pytest.raises(utm.UtmError, match="tail failed"):
        asyncio.run(ops.vm_tail("vm", str(tmp_path / "missing.log"), 10))


def test_guest_ipv4_rejects_unusable_and_malformed_addresses(monkeypatch):
    bad_ips = ["127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "-oProxyCommand=x.y", "fe80::1", "not-an-ip"]
    for bad in bad_ips:
        monkeypatch.setattr(utm, "ips", lambda vm, ip=bad: [ip])
        with pytest.raises(utm.UtmError, match="no IPv4"):
            transfer.guest_ipv4("vm")

    monkeypatch.setattr(utm, "ips", lambda vm: [*bad_ips, "192.168.64.5"])
    assert transfer.guest_ipv4("vm") == "192.168.64.5"


def test_ssh_rejects_unusable_ips_and_puts_double_dash_before_destination(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "alice")
    monkeypatch.delenv("UTM_MCP_SSH_KEY", raising=False)
    monkeypatch.delenv("GUESTPILOT_SSH_KEY", raising=False)
    monkeypatch.setattr(utm, "_capped", lambda *a, **k: pytest.fail("ssh invoked on invalid IP"))

    bad_ips = ["127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "-oProxyCommand=x.y", "fe80::1"]
    for bad in bad_ips:
        monkeypatch.setattr(utm, "ips", lambda vm, ip=bad: [ip])
        with pytest.raises(utm.UtmError, match="no IPv4"):
            utm._ssh("vm", ["echo", "hi"], 10)

    seen = {}

    def capped(cmd, timeout, input=None):
        seen["cmd"] = cmd
        return utm.ExecResult(0, "ok\n", "", False)

    monkeypatch.setattr(utm, "_capped", capped)
    monkeypatch.setattr(utm, "ips", lambda vm: [*bad_ips, "10.0.0.9"])
    utm._ssh("vm", ["echo", "hi"], 10)
    idx = seen["cmd"].index("--")
    assert seen["cmd"][idx + 1 :] == ["alice@10.0.0.9", "echo hi"]

    monkeypatch.setenv("UTM_MCP_SSH_USER", "-oProxyCommand=evil")
    monkeypatch.setenv("UTM_MCP_SSH_KEY", "/tmp/k")
    utm._ssh("vm", ["true"], 10)
    idx = seen["cmd"].index("--")
    assert seen["cmd"][idx - 4 : idx] == ["-i", "/tmp/k", "-o", "IdentitiesOnly=yes"]
    assert seen["cmd"][idx + 1 :] == ["-oProxyCommand=evil@10.0.0.9", "true"]
