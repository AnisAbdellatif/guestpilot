import subprocess

import pytest

from guestpilot import guest, transfer, utm, vms


@pytest.fixture
def mac(monkeypatch, tmp_path):
    seen = {"argv": [], "machine": "arm64\n", "pushed": []}

    def execute(vm, argv, timeout=60):
        seen["argv"].append(argv)
        if argv[0] == "uname":
            return utm.ExecResult(0, seen["machine"], "", False)
        if argv[:2] == ["sh", "-c"] and "printf" in argv[2]:
            return utm.ExecResult(0, "/Users/macos", "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    for name in ("guestpilot-agent-macos-arm64", "guestpilot-agent-macos-x64"):
        (tmp_path / name).write_bytes(b"macho")
    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "is_mac", lambda vm: True)
    monkeypatch.setattr(guest, "BIN", tmp_path)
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


def test_install_x64(mac):
    mac["machine"] = "x86_64\n"
    guest.install_helper("vm")
    assert mac["pushed"][0][0] == "guestpilot-agent-macos-x64"


def test_install_rejects_other_architectures(mac):
    mac["machine"] = "ppc\n"
    with pytest.raises(utm.UtmError, match="unsupported"):
        guest.install_helper("vm")


def test_connect_reads_the_token_from_the_users_library(mac, monkeypatch):
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    assert guest._connect("vm")[0] == "10.0.0.5"
    assert mac["argv"] == [["sh", "-c", 'cat "$HOME/Library/Application Support/guestpilot/token"']]


def test_ssh_needs_a_user(monkeypatch):
    monkeypatch.delenv("GUESTPILOT_SSH_USER", raising=False)
    with pytest.raises(utm.UtmError, match="GUESTPILOT_SSH_USER"):
        utm._ssh("vm", ["true"], 5)


def test_ssh_quotes_argv_and_uses_the_key(monkeypatch):
    monkeypatch.setenv("GUESTPILOT_SSH_USER", "macos")
    monkeypatch.setenv("GUESTPILOT_SSH_KEY", "/k")
    monkeypatch.setattr(utm, "ips", lambda vm: ["fe80::1", "10.0.0.7"])
    seen = {}

    def run(cmd, **k):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 3, "out", "err")

    monkeypatch.setattr(subprocess, "run", run)
    r = utm._ssh("vm", ["sh", "-c", "echo 'a b'"], 5)
    assert (r.exit_code, r.stdout, r.stderr) == (3, "out", "err")
    assert seen["cmd"][-2:] == ["macos@10.0.0.7", "sh -c 'echo '\"'\"'a b'\"'\"''"]
    assert "-i" in seen["cmd"] and "BatchMode=yes" in seen["cmd"]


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
