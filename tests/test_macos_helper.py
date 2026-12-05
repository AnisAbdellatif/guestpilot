import hashlib
import ssl
from pathlib import Path

import pytest

from utm_mcp import guest, macsign, transfer, utm

_FIXTURE_CERT = (Path(__file__).parent / "fixtures" / "helper-cert.pem").read_text()
_FIXTURE_FP = hashlib.sha256(ssl.PEM_cert_to_DER_cert(_FIXTURE_CERT)).hexdigest()


@pytest.fixture
def mac(monkeypatch, tmp_path):
    seen = {"argv": [], "machine": "arm64\n", "pushed": []}

    def execute(vm, argv, timeout=60):
        seen["argv"].append(argv)
        if argv[0] == "uname":
            return utm.ExecResult(0, seen["machine"], "", False)
        if argv[:2] == ["sh", "-c"] and "printf" in argv[2]:
            return utm.ExecResult(0, "/Users/macos", "", False)
        if argv[:2] == ["sh", "-c"] and "/token" in argv[2]:
            return utm.ExecResult(0, "tok\n", "", False)
        if argv[:2] == ["sh", "-c"] and "/cert.pem" in argv[2]:
            return utm.ExecResult(0, _FIXTURE_CERT, "", False)
        if argv[0] == "shasum":
            return utm.ExecResult(0, f"{hashlib.sha256(b'macho').hexdigest()}  {argv[2]}\n", "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    for name in ("utm-helper-macos-arm64", "utm-helper-macos-x64"):
        (tmp_path / name).write_bytes(b"macho")
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm("uuid-mac", vm, "started", "apple"))
    monkeypatch.setattr(utm, "execute", execute)
    monkeypatch.setattr(guest, "is_mac", lambda vm: True)
    monkeypatch.setattr(guest, "BIN", tmp_path)
    monkeypatch.setattr(macsign, "signed_copy", lambda src: src)
    monkeypatch.setattr(transfer, "transfer", lambda vm, local, path, upload: seen["pushed"].append((local.name, path, upload)))
    monkeypatch.setattr(guest, "call", lambda vm, method, path, **k: {"version": "0.5.0", "user": "macos", "session": "active"})
    return seen


def test_install_picks_the_arch_binary_and_never_puts_the_token_in_argv(mac):
    assert "installed" in guest.install_helper("vm")
    assert mac["pushed"] == [("utm-helper-macos-arm64", "/Users/macos/Library/Application Support/utm-mcp/utm-helper", False)]
    assert not any("secrets" in a or len(a) == 64 for argv in mac["argv"] for a in argv)


def test_install_x64(mac):
    mac["machine"] = "x86_64\n"
    guest.install_helper("vm")
    assert mac["pushed"][0][0] == "utm-helper-macos-x64"


def test_install_rejects_other_architectures(mac):
    mac["machine"] = "ppc\n"
    with pytest.raises(utm.UtmError, match="unsupported"):
        guest.install_helper("vm")


def test_connect_reads_the_token_from_the_users_library(mac, monkeypatch):
    guest._set_pin("uuid-mac", _FIXTURE_FP)
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    assert guest._connect("vm") == ("10.0.0.5", "tok", _FIXTURE_FP)
    assert mac["argv"] == [
        ["sh", "-c", 'cat "$HOME/Library/Application Support/utm-mcp/token"'],
        ["sh", "-c", 'cat "$HOME/Library/Application Support/utm-mcp/cert.pem"'],
    ]


def test_ssh_needs_a_user(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.delenv("UTM_MCP_SSH_USER", raising=False)
    with pytest.raises(utm.UtmError, match="UTM_MCP_SSH_USER"):
        utm._ssh("vm", ["true"], 5)


def test_ssh_quotes_argv_and_uses_the_key(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "macos")
    monkeypatch.setenv("UTM_MCP_SSH_KEY", "/k")
    monkeypatch.setattr(utm, "ips", lambda vm: ["fe80::1", "10.0.0.7"])
    seen = {}

    def capped(cmd, timeout, input=None):
        seen["cmd"] = cmd
        return utm.ExecResult(3, "out", "err", False)

    monkeypatch.setattr(utm, "_capped", capped)
    r = utm._ssh("vm", ["sh", "-c", "echo 'a b'"], 5)
    assert (r.exit_code, r.stdout, r.stderr) == (3, "out", "err")
    assert seen["cmd"][-2:] == ["macos@10.0.0.7", "sh -c 'echo '\"'\"'a b'\"'\"''"]
    assert "-i" in seen["cmd"] and "BatchMode=yes" in seen["cmd"]
    assert "HostKeyAlias=utm-vm" in seen["cmd"]
    assert "StrictHostKeyChecking=accept-new" in seen["cmd"]
    assert f"UserKnownHostsFile={tmp_path / 'known_hosts'}" in seen["cmd"]


def test_mac_input_goes_to_the_helper_not_qmp(monkeypatch):
    import asyncio

    from utm_mcp import qmp, server

    calls = []
    monkeypatch.setattr(utm, "find", lambda vm: utm.Vm("id1", vm, "started", "apple"))
    monkeypatch.setattr(guest, "is_mac", lambda vm: True)
    monkeypatch.setattr(guest, "call", lambda vm, method, path, body=None, **k: calls.append((method, path, body)) or {"ok": True})
    monkeypatch.setattr(qmp, "send_keys", lambda *a: pytest.fail("QMP used"))
    asyncio.run(server.vm_key("vm", ["cmd-space"]))
    asyncio.run(server.vm_type("vm", "héllo"))
    asyncio.run(server.vm_click("vm", 5, 6, "right", True))
    asyncio.run(server.vm_scroll("vm", 1, 2, -3))
    assert [c[2]["action"] for c in calls] == ["key", "type", "click", "scroll"]
    assert calls[2][2] == {"action": "click", "x": 5, "y": 6, "button": "right", "count": 2}


def test_uninstall_macos_runs_script_clears_conn_and_drops_pin(mac, monkeypatch):
    guest._set_pin("uuid-mac", _FIXTURE_FP)
    guest._set_pin("uuid-other", "b" * 64)
    guest._conn.clear()
    guest._conn["vm"] = ("10.0.0.5", "tok", _FIXTURE_FP)
    guest._conn["uuid-mac"] = ("10.0.0.5", "tok", _FIXTURE_FP)
    guest._conn["uuid-other"] = ("10.0.0.6", "tok2", "b" * 64)
    try:
        out = guest.uninstall_helper("vm")
        assert out.startswith("uninstalled")
        assert len(mac["argv"]) == 1 and mac["argv"][0][:2] == ["/bin/sh", "-c"]
        script = mac["argv"][0][2]
        for part in (
            "launchctl bootout gui/$(id -u)/com.utm-mcp.helper",
            "pkill -x utm-helper",
            'rm -f "$HOME/Library/LaunchAgents/com.utm-mcp.helper.plist"',
            'rm -rf "$HOME/Library/Application Support/utm-mcp"',
            'j=/private/tmp/utm-mcp-jobs; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"',
        ):
            assert part in script
        assert "vm" not in guest._conn
        assert "uuid-mac" not in guest._conn
        assert "uuid-other" in guest._conn
        assert guest._load_pins() == {"uuid-other": "b" * 64}

        guest._set_pin("uuid-mac", _FIXTURE_FP)
        monkeypatch.setattr(utm, "execute", lambda vm, argv, timeout=60: utm.ExecResult(1, "", "denied", False))
        with pytest.raises(utm.UtmError, match="uninstall failed"):
            guest.uninstall_helper("vm")
        assert guest._load_pins()["uuid-mac"] == _FIXTURE_FP
    finally:
        guest._conn.clear()
