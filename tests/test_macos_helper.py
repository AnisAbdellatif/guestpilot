import hashlib
import ssl
import subprocess
from pathlib import Path

import pytest

from guestpilot import guest, macsign, transfer, utm, vms
from helpers import posix_only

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

    for name in ("guestpilot-agent-macos-arm64", "guestpilot-agent-macos-x64"):
        (tmp_path / name).write_bytes(b"macho")
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-mac", vm, "started", "apple"))
    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "is_mac", lambda vm: True)
    monkeypatch.setattr(guest, "BIN", tmp_path)
    monkeypatch.setattr(macsign, "signed_copy", lambda src: src)
    monkeypatch.setattr(vms, "transfer", lambda vm, local, path, upload: seen["pushed"].append((local.name, path, upload)))
    monkeypatch.setattr(guest, "call", lambda vm, method, path, **k: {"version": "0.5.0", "user": "macos", "session": "active"})
    return seen


def test_install_picks_the_arch_binary_and_never_puts_the_token_in_argv(mac):
    assert "installed" in guest.install_helper("vm")
    assert mac["pushed"] == [("guestpilot-agent-macos-arm64", "/Users/macos/Library/Application Support/guestpilot/guestpilot-agent", False)]
    assert not any("secrets" in a or len(a) == 64 for argv in mac["argv"] for a in argv)


def test_install_removes_the_old_agent_first_and_ignores_its_failure(mac, monkeypatch):
    run, scripts = vms.execute, []

    def execute(vm, argv, timeout=60):
        scripts.append(argv[-1])
        if "utm-mcp" in " ".join(argv):
            return utm.ExecResult(1, "", "no such label", False)
        return run(vm, argv, timeout)

    monkeypatch.setattr(vms, "execute", execute)
    assert "installed" in guest.install_helper("vm")
    legacy = next(i for i, x in enumerate(scripts) if "com.utm-mcp.helper" in x)
    assert legacy < next(i for i, x in enumerate(scripts) if "/dev/urandom" in x) and "pkill -x utm-helper" in scripts[legacy]


@posix_only
def test_upgrade_preserves_current_jobs_and_uninstall_removes_them(mac, monkeypatch, tmp_path):
    current, legacy = tmp_path / "guestpilot-jobs", tmp_path / "utm-mcp-jobs"
    for path in (current, legacy):
        path.mkdir()
        (path / "sentinel").write_bytes(b"job history")
    execute = vms.execute

    def isolated_cleanup(vm, argv, timeout=60):
        if argv[:2] == ["/bin/sh", "-c"]:
            for line in argv[2].splitlines():
                if line.startswith("j="):
                    line = line.replace("/private/tmp/guestpilot-jobs", str(current)).replace("/private/tmp/utm-mcp-jobs", str(legacy))
                    subprocess.run(["/bin/sh", "-c", line + "; echo ok"], check=True, capture_output=True)
        return execute(vm, argv, timeout)

    monkeypatch.setattr(vms, "execute", isolated_cleanup)
    guest.install_helper("vm")
    assert (current / "sentinel").read_bytes() == b"job history"
    assert not legacy.exists()
    guest.uninstall_helper("vm")
    assert not current.exists()


def test_install_x64(mac):
    mac["machine"] = "x86_64\n"
    guest.install_helper("vm")
    assert mac["pushed"][0][0] == "guestpilot-agent-macos-x64"


def test_install_rejects_other_architectures(mac):
    mac["machine"] = "ppc\n"
    with pytest.raises(utm.UtmError, match="unsupported"):
        guest.install_helper("vm")


def test_connect_reads_the_token_from_the_users_library(mac, monkeypatch):
    guest._set_pin("uuid-mac", _FIXTURE_FP)
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    assert guest._connect("vm") == ("10.0.0.5", "tok", _FIXTURE_FP)
    assert mac["argv"] == [
        ["sh", "-c", 'cat "$HOME/Library/Application Support/guestpilot/token"'],
        ["sh", "-c", 'cat "$HOME/Library/Application Support/guestpilot/cert.pem"'],
    ]


def test_ssh_needs_a_user(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.delenv("GUESTPILOT_SSH_USER", raising=False)
    with pytest.raises(utm.UtmError, match="GUESTPILOT_SSH_USER"):
        utm._ssh("vm", ["true"], 5)


def test_ssh_quotes_argv_and_uses_the_key(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    monkeypatch.setenv("GUESTPILOT_SSH_USER", "macos")
    monkeypatch.setenv("GUESTPILOT_SSH_KEY", "/k")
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

    from guestpilot import qmp, server

    calls = []
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "apple"))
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
        assert len(mac["argv"]) == 2 and mac["argv"][-1][:2] == ["/bin/sh", "-c"]  # the old agent first, then this one
        script = mac["argv"][-1][2]
        for part in (
            "launchctl bootout gui/$(id -u)/com.guestpilot.agent",
            "pkill -x guestpilot-agent",
            'rm -f "$HOME/Library/LaunchAgents/com.guestpilot.agent.plist"',
            'rm -rf "$HOME/Library/Application Support/guestpilot"',
            'j=/private/tmp/guestpilot-jobs; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"',
        ):
            assert part in script
        assert "vm" not in guest._conn
        assert "uuid-mac" not in guest._conn
        assert "uuid-other" in guest._conn
        assert guest._load_pins() == {"uuid-other": "b" * 64}

        guest._set_pin("uuid-mac", _FIXTURE_FP)
        monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(1, "", "denied", False))
        with pytest.raises(utm.UtmError, match="uninstall failed"):
            guest.uninstall_helper("vm")
        assert guest._load_pins()["uuid-mac"] == _FIXTURE_FP
    finally:
        guest._conn.clear()
