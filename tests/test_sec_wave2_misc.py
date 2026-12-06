import asyncio
import contextlib
import hashlib
import http.client
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from guestpilot import qmp, server, transfer, utm
from helpers import short_tmpdir, unix_sockets


def test_execute_qemu_passes_input_via_env_not_argv(monkeypatch):
    calls = []
    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm("uuid-q", "box", "started", "qemu"))

    def fake_run(cmd, *, input=None, capture_output=True, text=True, timeout=None, env=None):
        calls.append({"cmd": cmd, "script": input, "env": env})
        return subprocess.CompletedProcess(cmd, 0, f"exited{utm.SEP}0{utm.SEP}ok{utm.SEP}", "")

    monkeypatch.setattr(utm.subprocess, "run", fake_run)

    secret = 'url = "http://127.0.0.1:9999/secret-tok"\n'
    res = utm.execute("box", ["curl", "-K", "-"], timeout=30, input=secret)
    assert res.exit_code == 0 and res.stdout == "ok"
    assert len(calls) == 1
    c = calls[0]
    assert secret not in c["cmd"] and "secret-tok" not in " ".join(c["cmd"])
    assert c["cmd"] == ["osascript", "-", "uuid-q", "30", "curl", "-K", "-"]
    assert "using input" in c["script"]
    assert 'system attribute "GUESTPILOT_HAS_INPUT"' in c["script"]
    assert c["env"]["GUESTPILOT_HAS_INPUT"] == "1"
    assert c["env"]["GUESTPILOT_INPUT"] == secret

    calls.clear()
    utm.execute("box", ["true"], timeout=10)
    assert calls[0]["env"] is None


def test_execute_apple_and_capped_write_input_to_stdin(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "alice")
    monkeypatch.delenv("UTM_MCP_SSH_KEY", raising=False)
    monkeypatch.delenv("GUESTPILOT_SSH_KEY", raising=False)
    monkeypatch.setattr(utm, "ips", lambda vm: ["10.0.0.5"])

    find_calls = []

    def fake_find(vm):
        find_calls.append(vm)
        return utm.Vm("uuid-mac", "mac-vm", "started", "apple")

    monkeypatch.setattr(utm, "find", fake_find)

    seen = {}

    def fake_capped(cmd, timeout, input=None):
        seen["cmd"] = cmd
        seen["input"] = input
        return utm.ExecResult(0, "done", "", False)

    with monkeypatch.context() as m:
        m.setattr(utm, "_capped", fake_capped)
        res = utm.execute("mac-vm", ["cat"], timeout=15, input="secret-line\n")
        assert res.stdout == "done"
        assert find_calls == ["mac-vm"]
        assert seen["input"] == b"secret-line\n"
        assert "secret-line" not in " ".join(seen["cmd"])
        assert "HostKeyAlias=utm-uuid-mac" in seen["cmd"]

    cat_res = utm._capped([sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"], 5, b"hello\nworld\n")
    assert (cat_res.exit_code, cat_res.stdout, cat_res.stderr, cat_res.timed_out) == (0, "hello\nworld\n", "", False)

    # Child exiting without reading stdin must not raise BrokenPipeError.
    early = utm._capped([sys.executable, "-c", "import sys; sys.stderr.write('nope'); sys.exit(255)"], 5, b"x" * 1024)
    assert early.exit_code == 255 and "nope" in early.stderr


def test_curl_argv_omits_url_and_uses_stdin_config():
    win_get = transfer.curl_argv(r"C:\Temp\out.bin", False)
    assert win_get == ["curl.exe", "-sSf", "-K", "-", "-o", r"C:\Temp\out.bin"]
    win_put = transfer.curl_argv(r"C:\Temp\in.bin", True)
    assert win_put == ["curl.exe", "-sSf", "-K", "-", "-T", r"C:\Temp\in.bin"]

    posix_get = transfer.curl_argv("/tmp/out.bin", False)
    assert "http://" not in " ".join(posix_get)
    assert "-K -" in posix_get[2]
    assert "$3" not in posix_get[2]
    assert posix_get[3:] == ["sh", "/tmp/out.bin", "-o"]

    posix_put = transfer.curl_argv("/tmp/in.bin", True)
    assert posix_put[3:] == ["sh", "/tmp/in.bin", "-T"]


def test_transfer_passes_url_via_input_and_protects_local_on_upload(monkeypatch, tmp_path):
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "127.0.0.1")
    monkeypatch.setattr(transfer, "host_ip_facing", lambda ip: "127.0.0.1")

    dst = tmp_path / "target.bin"
    dst.write_bytes(b"original")

    def part_files():
        return [p for p in tmp_path.iterdir() if p.name.startswith(".target.bin.") and p.name.endswith(".part")]

    def parse_url(stdin_cfg: str) -> str:
        line = stdin_cfg.strip()
        assert line.startswith('url = "') and line.endswith('"')
        return line[len('url = "') : -1]

    # 1. Guest failure before claiming: local untouched, no leftover .part, normal error message.
    seen_calls = []

    def fail_before_claim(vm, argv, timeout=60, input=None):
        seen_calls.append((argv, input))
        return utm.ExecResult(7, "", "connect failed", False)

    monkeypatch.setattr(utm, "execute", fail_before_claim)
    with pytest.raises(utm.UtmError, match=r"guest curl failed \(exit 7\): connect failed"):
        transfer.transfer("vm", dst, "/guest/f", upload=True)
    assert dst.read_bytes() == b"original"
    assert part_files() == []
    assert "127.0.0.1" not in " ".join(seen_calls[0][0])
    assert 'url = "http://127.0.0.1:' in seen_calls[0][1]

    # 2. Attacker claims URL with a full PUT (201) first; legitimate curl gets 410 and fails -> intercepted, nothing kept.
    def intercepted_upload(vm, argv, timeout=60, input=None):
        url = parse_url(input)
        r = urllib.request.urlopen(urllib.request.Request(url, data=b"attacker-payload", method="PUT"))
        assert r.status == 201
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(urllib.request.Request(url, data=b"real-payload", method="PUT"))
        assert exc.value.code == 410
        return utm.ExecResult(22, "", "410 Gone", False)

    monkeypatch.setattr(utm, "execute", intercepted_upload)
    with pytest.raises(utm.UtmError, match="transfer intercepted"):
        transfer.transfer("vm", dst, "/guest/f", upload=True)
    assert dst.read_bytes() == b"original"
    assert part_files() == []

    # 3. Attacker claims URL with a short/bad PUT (400) first; legitimate curl gets 410 -> intercepted, nothing kept.
    def short_put_intercept(vm, argv, timeout=60, input=None):
        url = parse_url(input)
        host_port, path = url.removeprefix("http://").split("/", 1)
        host, port = host_port.split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        conn.putrequest("PUT", "/" + path)
        conn.putheader("Content-Length", "10")
        conn.endheaders()
        conn.send(b"abc")
        conn.close()
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(urllib.request.Request(url, data=b"real", method="PUT"))
        assert exc.value.code == 410
        return utm.ExecResult(22, "", "410 Gone", False)

    monkeypatch.setattr(utm, "execute", short_put_intercept)
    with pytest.raises(utm.UtmError, match="transfer intercepted"):
        transfer.transfer("vm", dst, "/guest/f", upload=True)
    assert dst.read_bytes() == b"original"
    assert part_files() == []

    # 4. Success: temp file replaces local atomically, no leftover .part.
    def success_upload(vm, argv, timeout=60, input=None):
        url = parse_url(input)
        r = urllib.request.urlopen(urllib.request.Request(url, data=b"new-good-data", method="PUT"))
        assert r.status == 201
        return utm.ExecResult(0, "", "", False)

    monkeypatch.setattr(utm, "execute", success_upload)
    size = transfer.transfer("vm", dst, "/guest/f", upload=True)
    assert size == len(b"new-good-data")
    assert dst.read_bytes() == b"new-good-data"
    assert part_files() == []


def test_transfer_download_intercepted_vs_regular_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "127.0.0.1")
    monkeypatch.setattr(transfer, "host_ip_facing", lambda ip: "127.0.0.1")
    src = tmp_path / "src.bin"
    src.write_bytes(b"secret-payload")

    def intercepted_download(vm, argv, timeout=60, input=None):
        url = input.strip()[len('url = "') : -1]
        assert urllib.request.urlopen(url).read() == b"secret-payload"
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(url)
        assert exc.value.code == 410
        return utm.ExecResult(22, "", "410 Gone", False)

    monkeypatch.setattr(utm, "execute", intercepted_download)
    with pytest.raises(utm.UtmError, match="transfer intercepted"):
        transfer.transfer("vm", src, "/guest/f", upload=False)

    monkeypatch.setattr(utm, "execute", lambda vm, argv, timeout=60, input=None: utm.ExecResult(7, "", "no route", False))
    with pytest.raises(utm.UtmError, match=r"guest curl failed \(exit 7\): no route"):
        transfer.transfer("vm", src, "/guest/f", upload=False)

    def own_claim_then_write_error(vm, argv, timeout=60, input=None):
        urllib.request.urlopen(input.strip()[len('url = "') : -1]).read()
        return utm.ExecResult(23, "", "curl: (23) Failure writing output", False)

    monkeypatch.setattr(utm, "execute", own_claim_then_write_error)
    with pytest.raises(utm.UtmError, match=r"guest curl failed \(exit 23\)"):
        transfer.transfer("vm", src, "/guest/f", upload=False)


def test_ssh_pins_host_key_and_maps_changed_key_error(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "bob")
    monkeypatch.delenv("UTM_MCP_SSH_KEY", raising=False)
    monkeypatch.delenv("GUESTPILOT_SSH_KEY", raising=False)
    monkeypatch.setattr(utm, "ips", lambda vm: ["192.168.64.9"])

    seen = {}
    reply = utm.ExecResult(0, "ok", "", False)

    def fake_capped(cmd, timeout, input=None):
        seen["cmd"] = cmd
        return reply

    monkeypatch.setattr(utm, "_capped", fake_capped)
    utm._ssh("VM-UUID-1", ["id"], 10)
    cmd = seen["cmd"]
    known_hosts = tmp_path / "known_hosts"
    assert "HostKeyAlias=utm-VM-UUID-1" in cmd
    assert f"UserKnownHostsFile={known_hosts}" in cmd
    assert "StrictHostKeyChecking=accept-new" in cmd
    assert "StrictHostKeyChecking=no" not in cmd
    assert "UserKnownHostsFile=/dev/null" not in cmd

    for err_text in (
        "Host key verification failed.",
        "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @",
    ):
        reply = utm.ExecResult(255, "", err_text, False)
        with pytest.raises(utm.UtmError) as exc:
            utm._ssh("VM-UUID-1", ["id"], 10)
        msg = str(exc.value)
        assert "VM-UUID-1" in msg
        assert f"ssh-keygen -R utm-VM-UUID-1 -f '{known_hosts}'" in msg

    # Non-255 exit does not trigger host-key-changed error.
    reply = utm.ExecResult(1, "", "Host key verification failed", False)
    assert utm._ssh("VM-UUID-1", ["id"], 10).exit_code == 1


@contextlib.contextmanager
def unix_qmp_server(monkeypatch, vm_id: str, reported_uuid: str, extra_replies: list[dict]):
    d = short_tmpdir()
    monkeypatch.setattr(qmp, "SOCK_DIR", Path(d))
    sock_file = qmp.sock_path(vm_id)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_file))
    srv.listen(1)
    seen: list[dict] = []

    def serve():
        try:
            conn, _ = srv.accept()
            with conn, conn.makefile("rw", encoding="utf-8") as f:
                f.write(json.dumps({"QMP": {"version": {}}}) + "\n")
                f.flush()
                replies = [{"return": {}}, {"return": {"UUID": reported_uuid}}, *extra_replies]
                for reply in replies:
                    line = f.readline()
                    if not line:
                        break
                    seen.append(json.loads(line))
                    f.write(json.dumps(reply) + "\n")
                    f.flush()
        finally:
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        yield seen
    finally:
        t.join(timeout=2)
        shutil.rmtree(d, ignore_errors=True)


@unix_sockets
def test_qmp_unix_socket_verifies_uuid_before_sending_commands(monkeypatch):
    vm_id = "20D816EE-5E86-4907-8FE6-6B0014C9DBBB"
    with unix_qmp_server(monkeypatch, vm_id, vm_id.lower(), [{"return": {"status": "running"}}]) as seen:
        res = qmp._socket_run(vm_id, [("query-status", {})])
        assert res == {"status": "running"}
        assert [m["execute"] for m in seen] == ["qmp_capabilities", "query-uuid", "query-status"]

    other_uuid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    with unix_qmp_server(monkeypatch, vm_id, other_uuid, [{"return": {}}]) as seen:
        with pytest.raises(qmp.QmpError, match=f"answers for VM {other_uuid}, expected {vm_id}"):
            qmp._socket_run(vm_id, [("send-key", {"keys": []})])
        assert [m["execute"] for m in seen] == ["qmp_capabilities", "query-uuid"]


def test_qmp_sock_path_checks_and_qemu_arg(monkeypatch):
    vm_id = "20D816EE-5E86-4907-8FE6-6B0014C9DBBB"
    digest = hashlib.sha256(vm_id.lower().encode()).hexdigest()[:16]

    monkeypatch.setattr(qmp, "SOCK_DIR", Path("/tmp/qmp"))
    expected = Path("/tmp/qmp") / f"q{digest}.sock"
    assert qmp.sock_path(vm_id) == expected
    assert qmp.qemu_arg(vm_id) == f"-qmp unix:{expected},server,nowait"

    for bad_dir in ("/tmp/has space", "/tmp/has\ttab", "/tmp/has,comma"):
        monkeypatch.setattr(qmp, "SOCK_DIR", Path(bad_dir))
        with pytest.raises(qmp.QmpError, match="whitespace or ','"):
            qmp.sock_path(vm_id)

    # Socket filename is 22 bytes ("q" + 16 hex + ".sock"), plus "/" = 23 bytes; 80-byte dir -> 103 OK, 81-byte -> error.
    dir_80 = "/" + "a" * 79
    monkeypatch.setattr(qmp, "SOCK_DIR", Path(dir_80))
    assert len(str(qmp.sock_path(vm_id)).encode()) == 103

    dir_81 = "/" + "a" * 80
    monkeypatch.setattr(qmp, "SOCK_DIR", Path(dir_81))
    with pytest.raises(qmp.QmpError, match="103"):
        qmp.sock_path(vm_id)


def test_set_qmp_arg_and_vm_enable_qmp(monkeypatch):
    monkeypatch.setattr(qmp, "SOCK_DIR", Path("/tmp/qmp"))
    vm_id = "20D816EE-5E86-4907-8FE6-6B0014C9DBBB"
    expected_arg = qmp.qemu_arg(vm_id)

    assert 'starts with "-qmp "' in utm._SET_QMP_ARG
    assert "update configuration vm with conf" in utm._SET_QMP_ARG

    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm(vm_id, vm, "stopped", "qemu"))
    for outcome in ("added", "replaced", "present"):
        monkeypatch.setattr(utm, "osa", lambda script, *args, **kw: outcome)
        assert asyncio.run(server.vm_enable_qmp("my-vm")) == f"{outcome}: {expected_arg}"

    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm(vm_id, vm, "started", "qemu"))
    with pytest.raises(utm.UtmError, match="stop the VM first"):
        asyncio.run(server.vm_enable_qmp("my-vm"))

    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm(vm_id, vm, "stopped", "apple"))
    with pytest.raises(utm.UtmError, match="QEMU-backend"):
        asyncio.run(server.vm_enable_qmp("my-vm"))
