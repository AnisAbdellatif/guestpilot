import hashlib
import re
import subprocess
from pathlib import Path

import pytest

from guestpilot import guest, macsign, transfer, utm, vms
from helpers import posix_only

_FIXTURE_CERT = (Path(__file__).parent / "fixtures" / "helper-cert.pem").read_text()


def test_windows_install_generates_token_in_guest_not_argv(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-win", vm, "started", "qemu"))
    exe = tmp_path / "guestpilot-agent-arm64.exe"
    exe.write_bytes(b"pe")
    scripts = []

    def fake_ps(vm, script, timeout=30):
        scripts.append(script)
        if "Win32_Processor" in script:
            return "12"
        return "ok"

    def fake_exec(vm, argv, timeout=15):
        if argv[-1].endswith("token"):
            return utm.ExecResult(0, "tok1\n", "", False)
        return utm.ExecResult(0, _FIXTURE_CERT, "", False)

    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
    monkeypatch.setattr(guest, "is_windows", lambda vm: True)
    monkeypatch.setattr(guest, "_ps", fake_ps)
    monkeypatch.setattr(vms, "execute", fake_exec)
    monkeypatch.setattr(guest, "binary", lambda name: exe)
    monkeypatch.setattr(vms, "transfer", lambda *a, **k: 2)
    monkeypatch.setattr(guest, "_verify_binary", lambda *a, **k: None)
    monkeypatch.setattr(guest, "_await_helper", lambda vm, who: f"installed as {who}")

    assert guest.install_helper("vm") == "installed as SYSTEM"
    assert len(scripts) == 4  # arch probe, old-agent removal, _PREPARE, _START
    for s in scripts:
        assert not re.search(r"[0-9a-fA-F]{64}", s)

    prepared = guest._PREPARE.format(dir=guest.DIR, task=guest.TASK)
    assert "RandomNumberGenerator" in prepared
    assert "WriteAllText" in prepared


def test_prepare_and_uninstall_scripts_reparse_and_owner_hardening():
    prepared = guest._PREPARE.format(dir=guest.DIR, task=guest.TASK)
    assert "ReparsePoint" in prepared
    assert 'throw "refusing: $d is a reparse point"' in prepared
    assert "Security.Principal.SecurityIdentifier" in prepared
    assert "S-1-5-18" in prepared and "S-1-5-32-544" in prepared
    assert "icacls $d /setowner '*S-1-5-18' /T /C /L /Q" in prepared

    uninstalled = guest._UNINSTALL.format(dir=guest.DIR, task=guest.TASK, agent=guest.AGENT)
    assert "Remove-Item -Recurse" not in uninstalled
    assert "ReparsePoint" in uninstalled
    assert rf"[IO.Directory]::Delete('{guest.DIR}', $false)" in uninstalled
    assert rf'cmd /c rd /s /q "{guest.DIR}"' in uninstalled
    assert f"if (Test-Path '{guest.DIR}') {{ 'dir still there' }}" in uninstalled
    assert f"elseif (Get-ScheduledTask -TaskName '{guest.TASK}') {{ 'task still there' }}" in uninstalled
    assert "elseif (Get-NetFirewallRule -DisplayName guestpilot-agent) { 'firewall rule still there' }" in uninstalled
    assert "else { 'ok' }" in uninstalled


@pytest.mark.parametrize(
    "kind, guest_path, expected_cmd",
    [
        ("linux", "/var/lib/guestpilot/guestpilot-agent", "sha256sum"),
        ("macos", "/Users/u/Library/Application Support/guestpilot/guestpilot-agent", "shasum"),
        ("windows", r"C:\ProgramData\guestpilot\guestpilot-agent.exe", "Get-FileHash"),
    ],
)
def test_verify_binary_passes_on_matching_digest(monkeypatch, tmp_path, kind, guest_path, expected_cmd):
    exe = tmp_path / "helper.bin"
    exe.write_bytes(b"helper-payload")
    digest = hashlib.sha256(b"helper-payload").hexdigest()
    seen = []

    def fake_ps(vm, script, timeout=30):
        seen.append(script)
        return digest.upper()

    def fake_exec(vm, argv, timeout=60):
        seen.append(argv)
        return utm.ExecResult(0, f"{digest}  {guest_path}\n", "", False)

    monkeypatch.setattr(guest, "_ps", fake_ps)
    monkeypatch.setattr(vms, "execute", fake_exec)

    guest._verify_binary("vm", exe, guest_path, kind)
    assert len(seen) == 1
    if kind == "windows":
        assert expected_cmd in seen[0] and guest_path in seen[0]
    else:
        assert seen[0][0] == expected_cmd and seen[0][-1] == guest_path


@pytest.mark.parametrize("kind", ["linux", "macos", "windows"])
@pytest.mark.parametrize("mode", ["mismatch", "error"])
def test_verify_binary_mismatch_or_error_deletes_and_raises(monkeypatch, tmp_path, kind, mode):
    exe = tmp_path / "helper.bin"
    exe.write_bytes(b"helper-payload")
    guest_path = r"C:\ProgramData\guestpilot\guestpilot-agent.exe" if kind == "windows" else "/tmp/guestpilot-agent"
    calls = []

    def fake_ps(vm, script, timeout=30):
        calls.append(script)
        if "Get-FileHash" in script:
            if mode == "error":
                raise utm.UtmError("Get-FileHash failed")
            return "0" * 64
        return ""

    def fake_exec(vm, argv, timeout=60):
        calls.append(argv)
        if argv[0] in ("sha256sum", "shasum"):
            if mode == "error":
                return utm.ExecResult(1, "", "missing", False)
            return utm.ExecResult(0, f"{'0' * 64}  {guest_path}\n", "", False)
        return utm.ExecResult(0, "", "", False)

    monkeypatch.setattr(guest, "_ps", fake_ps)
    monkeypatch.setattr(vms, "execute", fake_exec)

    with pytest.raises(utm.UtmError, match="SHA-256 mismatch"):
        guest._verify_binary("vm", exe, guest_path, kind)

    assert len(calls) == 2
    if kind == "windows":
        assert "Remove-Item -LiteralPath" in calls[1] and "-Force" in calls[1] and guest_path in calls[1]
    else:
        assert calls[1] == ["rm", "-f", guest_path]


@pytest.mark.parametrize("os_kind", ["windows", "linux", "macos"])
def test_installers_verify_after_transfer_and_before_start(monkeypatch, tmp_path, os_kind):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", vm, "started", "apple" if os_kind == "macos" else "qemu"))
    exe = tmp_path / "helper"
    exe.write_bytes(b"bin")
    signed_copy_path = tmp_path / "helper.signed"
    events = []

    def fake_signed_copy(src):
        events.append("sign")
        signed_copy_path.write_bytes(src.read_bytes())
        return signed_copy_path

    monkeypatch.setattr(guest, "is_mac", lambda vm: os_kind == "macos")
    monkeypatch.setattr(guest, "is_windows", lambda vm: os_kind == "windows")
    monkeypatch.setattr(guest, "binary", lambda name: exe)
    monkeypatch.setattr(macsign, "signed_copy", fake_signed_copy)
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    monkeypatch.setattr(transfer, "host_ip_facing", lambda ip: "10.0.0.1")
    monkeypatch.setattr(guest, "_await_helper", lambda vm, who: events.append("await") or "ok")

    def fake_transfer(vm, local, path, upload):
        events.append(("transfer", path))
        return 3

    def fake_verify(vm, local, path, kind):
        events.append(("verify", kind, path))

    def fake_ps(vm, script, timeout=30):
        if "Win32_Processor" in script:
            return "12"
        if "New-ScheduledTaskAction" in script:
            events.append("start")
        else:
            events.append("prepare")
        return "ok"

    def fake_sh(vm, script, what):
        if "starting" in what:
            events.append("start")
        else:
            events.append(what)

    def fake_exec(vm, argv, timeout=60):
        if argv[0] == "uname":
            return utm.ExecResult(0, "aarch64\n" if os_kind == "linux" else "arm64\n", "", False)
        if argv[:2] == ["sh", "-c"] and "printf" in argv[2]:
            return utm.ExecResult(0, "/Users/macos", "", False)
        if argv[-1].endswith("token") or (argv[0] == "sh" and "token" in argv[2]):
            return utm.ExecResult(0, "tok1\n", "", False)
        if argv[-1].endswith("cert.pem") or (argv[0] == "sh" and "cert.pem" in argv[2]):
            return utm.ExecResult(0, _FIXTURE_CERT, "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    monkeypatch.setattr(vms, "transfer", fake_transfer)
    monkeypatch.setattr(guest, "_verify_binary", fake_verify)
    monkeypatch.setattr(guest, "_ps", fake_ps)
    monkeypatch.setattr(guest, "_sh", fake_sh)
    monkeypatch.setattr(vms, "execute", fake_exec)

    assert guest.install_helper("vm") == "ok"
    t_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "transfer")
    v_idx = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "verify")
    s_idx = events.index("start")
    assert v_idx == t_idx + 1
    assert v_idx < s_idx
    if os_kind == "macos":
        assert events.index("sign") < t_idx
        assert not signed_copy_path.exists()


@pytest.mark.parametrize("os_kind", ["windows", "linux", "macos"])
def test_installers_do_not_start_when_verify_fails(monkeypatch, tmp_path, os_kind):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    exe = tmp_path / "helper"
    exe.write_bytes(b"bin")
    signed_copy_path = tmp_path / "helper.signed"
    started_or_signed = []

    def fake_signed_copy(src):
        signed_copy_path.write_bytes(src.read_bytes())
        return signed_copy_path

    monkeypatch.setattr(guest, "is_mac", lambda vm: os_kind == "macos")
    monkeypatch.setattr(guest, "is_windows", lambda vm: os_kind == "windows")
    monkeypatch.setattr(guest, "binary", lambda name: exe)
    monkeypatch.setattr(macsign, "signed_copy", fake_signed_copy)
    monkeypatch.setattr(vms, "transfer", lambda *a, **k: 3)

    def fake_ps(vm, script, timeout=30):
        if "Win32_Processor" in script:
            return "12"
        if "Get-FileHash" in script:
            return "bad" * 16
        if "New-ScheduledTaskAction" in script:
            started_or_signed.append("start")
        return "ok"

    def fake_sh(vm, script, what):
        if "signing" in what or "starting" in what:
            started_or_signed.append(what)

    def fake_exec(vm, argv, timeout=60):
        if argv[0] == "uname":
            return utm.ExecResult(0, "aarch64\n" if os_kind == "linux" else "arm64\n", "", False)
        if argv[:2] == ["sh", "-c"] and "printf" in argv[2]:
            return utm.ExecResult(0, "/Users/macos", "", False)
        if argv[0] in ("sha256sum", "shasum"):
            return utm.ExecResult(0, f"{'0' * 64}  {argv[-1]}\n", "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    monkeypatch.setattr(guest, "_ps", fake_ps)
    monkeypatch.setattr(guest, "_sh", fake_sh)
    monkeypatch.setattr(vms, "execute", fake_exec)

    with pytest.raises(utm.UtmError, match="SHA-256 mismatch"):
        guest.install_helper("vm")
    assert started_or_signed == []
    assert not signed_copy_path.exists()


@posix_only
def test_mac_uninstall_cleans_jobs_dir_only_when_owned_and_not_symlink(tmp_path):
    script = guest._MAC_UNINSTALL.format(dir=guest.MAC_DIR, label=guest.MAC_LABEL, agent=guest.AGENT, jobs="/private/tmp/guestpilot-jobs")
    assert 'j=/private/tmp/guestpilot-jobs; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"' in script
    assert script.strip().endswith("echo ok")

    # Exercise the exact shell condition against a temp directory, a symlink, and a missing path.
    jobs_dir = tmp_path / "jobs-dir"
    jobs_dir.mkdir()
    (jobs_dir / "1.log").write_text("log")
    r = subprocess.run(["/bin/sh", "-c", f'j="{jobs_dir}"; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"; echo ok'], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "ok" and not jobs_dir.exists()

    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("safe")
    link = tmp_path / "jobs-link"
    link.symlink_to(victim)
    r = subprocess.run(["/bin/sh", "-c", f'j="{link}"; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"; echo ok'], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "ok" and link.is_symlink() and (victim / "keep").exists()

    missing = tmp_path / "nonexistent"
    r = subprocess.run(["/bin/sh", "-c", f'j="{missing}"; [ -O "$j" ] && [ ! -L "$j" ] && rm -rf "$j"; echo ok'], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "ok"


@posix_only
@pytest.mark.parametrize("fw_kind", ["ufw", "firewalld"])
def test_linux_firewall_removes_stale_host_ip_rule_before_adding_new(tmp_path, fw_kind):
    state_dir = tmp_path / "guestpilot"
    state_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "fw.log"

    if fw_kind == "ufw":
        ufw = bin_dir / "ufw"
        ufw.write_text(f"#!/bin/sh\necho \"ufw $*\" >> \"{log_file}\"\n[ \"$1\" = status ] && echo \"Status: active\"\nexit 0\n")
        ufw.chmod(0o755)
    else:
        fwcmd = bin_dir / "firewall-cmd"
        fwcmd.write_text(f"#!/bin/sh\necho \"firewall-cmd $*\" >> \"{log_file}\"\nexit 0\n")
        fwcmd.chmod(0o755)

    env = {"PATH": f"{bin_dir}:/bin:/usr/bin", "HOME": str(tmp_path)}

    def run_fw(host: str) -> str:
        script = guest._LINUX_FIREWALL.format(dir=str(state_dir), host=host, port=guest.PORT)
        res = subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, text=True, check=True)
        assert res.stdout.strip() == "ok"
        return (state_dir / "host_ip").read_text().strip()

    assert run_fw("10.0.0.1") == "10.0.0.1"
    log_first = log_file.read_text()
    assert "delete" not in log_first and "remove-rich-rule" not in log_first

    log_file.write_text("")
    assert run_fw("10.0.0.1") == "10.0.0.1"
    log_same = log_file.read_text()
    assert "delete" not in log_same and "remove-rich-rule" not in log_same

    log_file.write_text("")
    assert run_fw("10.0.0.2") == "10.0.0.2"
    lines = log_file.read_text().splitlines()
    if fw_kind == "ufw":
        del_idx = next(i for i, l in enumerate(lines) if "delete allow from 10.0.0.1 to any port 47123 proto tcp" in l)
        add_idx = next(i for i, l in enumerate(lines) if "allow from 10.0.0.2 to any port 47123 proto tcp" in l)
        assert del_idx < add_idx
    else:
        perm_del = next(i for i, l in enumerate(lines) if "--permanent --remove-rich-rule=rule family=ipv4 source address=10.0.0.1 port port=47123 protocol=tcp accept" in l)
        live_del = next(i for i, l in enumerate(lines) if "firewall-cmd --remove-rich-rule=rule family=ipv4 source address=10.0.0.1 port port=47123 protocol=tcp accept" in l)
        perm_add = next(i for i, l in enumerate(lines) if "--permanent --add-rich-rule=rule family=ipv4 source address=10.0.0.2 port port=47123 protocol=tcp accept" in l)
        assert perm_del < perm_add and live_del < perm_add
