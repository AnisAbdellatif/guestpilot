import base64
import hashlib
import ssl
import urllib.error
from pathlib import Path

import pytest

from guestpilot import guest, transfer, utm, vms

_FIXTURE_CERT = (Path(__file__).parent / "fixtures" / "helper-cert.pem").read_text()
_FIXTURE_FP = hashlib.sha256(ssl.PEM_cert_to_DER_cert(_FIXTURE_CERT)).hexdigest()


@pytest.fixture
def linux(monkeypatch, tmp_path):
    seen = {"argv": [], "machine": "aarch64\n", "pushed": []}

    def execute(vm, argv, timeout=60):
        seen["argv"].append(argv)
        if argv[0] == "uname":
            return utm.ExecResult(0, seen["machine"], "", False)
        if argv == ["cat", "/var/lib/guestpilot/token"]:
            return utm.ExecResult(*seen.get("cat", (0, "tok\n", "", False)))
        if argv == ["cat", "/var/lib/guestpilot/cert.pem"]:
            return utm.ExecResult(*seen.get("cert", (0, _FIXTURE_CERT, "", False)))
        if argv[0] == "sha256sum":
            return utm.ExecResult(0, f"{hashlib.sha256(b'elf').hexdigest()}  {argv[1]}\n", "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    for name in ("guestpilot-agent-linux-arm64", "guestpilot-agent-linux-x64"):
        (tmp_path / name).write_bytes(b"elf")
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-linux", vm, "started", "qemu"))
    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "is_windows", lambda vm: False)
    monkeypatch.setattr(guest, "BIN", tmp_path)
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    monkeypatch.setattr(vms, "peer_ip", lambda vm, ip: "10.0.0.1")
    monkeypatch.setattr(vms, "transfer", lambda vm, local, path, upload: seen["pushed"].append((local.name, path, upload)))
    monkeypatch.setattr(guest, "call", lambda vm, method, path, body=None, query=None, timeout=60: {"version": "0.4.0", "user": "xubuntu", "session": "active"})
    return seen


def test_connect_reads_the_linux_token_file(linux, monkeypatch):
    guest._set_pin("uuid-linux", _FIXTURE_FP)
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    assert guest._connect("vm") == ("10.0.0.5", "tok", _FIXTURE_FP)
    assert linux["argv"] == [["cat", "/var/lib/guestpilot/token"], ["cat", "/var/lib/guestpilot/cert.pem"]]


def test_connect_without_a_token_says_to_install(linux):
    linux["cat"] = (1, "", "No such file", False)
    with pytest.raises(guest.HelperError, match="not installed"):
        guest._connect("vm")


@pytest.mark.parametrize("machine, binary", [("aarch64\n", "guestpilot-agent-linux-arm64"), ("x86_64\n", "guestpilot-agent-linux-x64")])
def test_install_picks_the_arch_binary_and_keeps_the_token_out_of_argv(linux, machine, binary):
    linux["machine"] = machine
    out = guest.install_helper("vm")
    assert out == "installed: helper 0.4.0 as root, user xubuntu, session active"
    assert linux["pushed"] == [(binary, "/var/lib/guestpilot/guestpilot-agent", False)]
    scripts = [a[2] for a in linux["argv"] if a[:2] == ["/bin/sh", "-c"]]
    assert len(scripts) == 4
    assert "systemctl disable --now utm-mcp-helper" in scripts[0] and "rm -rf /var/lib/utm-mcp" in scripts[0]  # the old agent goes first
    assert "/dev/urandom" in scripts[1] and "> /var/lib/guestpilot/token" in scripts[1]
    assert "ExecStart=/var/lib/guestpilot/guestpilot-agent --supervise" in scripts[2] and "Restart=always" in scripts[2]
    assert "ufw allow from 10.0.0.1 to any port 47123 proto tcp" in scripts[3] and "firewall-cmd" in scripts[3]
    # the token is made inside the guest: nothing sent to it can contain a hex token
    assert not any(len(tok) >= 32 and set(tok) <= set("0123456789abcdef") for a in linux["argv"] for tok in " ".join(a).split())


def test_install_rejects_other_architectures(linux):
    linux["machine"] = "riscv64\n"
    with pytest.raises(utm.UtmError, match="riscv64"):
        guest.install_helper("vm")
    assert linux["pushed"] == []


def test_install_needs_the_built_binary(linux, monkeypatch, tmp_path):
    monkeypatch.setattr(guest, "BIN", tmp_path / "empty")
    monkeypatch.setattr(guest.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("offline")))
    with pytest.raises(utm.UtmError, match="build_agent"):
        guest.install_helper("vm")


def test_install_reports_a_failing_prepare(linux, monkeypatch):
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0 if argv[0] == "uname" else 1, "aarch64" if argv[0] == "uname" else "", "mkdir: denied", False))
    with pytest.raises(utm.UtmError, match="preparing the guest failed"):
        guest.install_helper("vm")


class _Resp:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self):
        return self.data


@pytest.fixture
def release(monkeypatch, tmp_path):
    bin_dir = tmp_path / "bin"
    monkeypatch.setattr(guest, "BIN", bin_dir)
    monkeypatch.setattr(guest.importlib.metadata, "version", lambda n: "9.9.9")
    files = {"guestpilot-agent-linux-x64": b"elf-bytes"}
    urls = []

    def urlopen(url, timeout=None):
        urls.append(url)
        base, _, name = url.rpartition("/")
        if name == "SHA256SUMS":
            return _Resp("".join(f"{hashlib.sha256(v).hexdigest()} *{k}\n" for k, v in files.items()).encode())
        if name in files:
            return _Resp(files[name])
        raise urllib.error.HTTPError(url, 404, "nope", {}, None)

    monkeypatch.setattr(guest.urllib.request, "urlopen", urlopen)
    return bin_dir, files, urls


def test_binary_downloads_verifies_and_writes_atomically(release):
    bin_dir, files, urls = release
    exe = guest.binary("guestpilot-agent-linux-x64")
    assert exe.read_bytes() == b"elf-bytes" and not list(bin_dir.glob("*.part"))
    assert urls[0] == "https://github.com/AnisAbdellatif/guestpilot/releases/download/v9.9.9/SHA256SUMS"
    urls.clear()
    guest.binary("guestpilot-agent-linux-x64")  # present: no network
    assert urls == []


def test_binary_rejects_a_hash_mismatch(release):
    bin_dir, files, _ = release
    real = files["guestpilot-agent-linux-x64"]
    files["guestpilot-agent-linux-x64"] = b"tampered"  # SHA256SUMS now describes the tampered bytes...
    orig = guest._download
    guest._download = lambda url: real if url.endswith("x64") else orig(url)  # ...but the file served differs
    try:
        with pytest.raises(utm.UtmError, match="SHA256"):
            guest.binary("guestpilot-agent-linux-x64")
    finally:
        guest._download = orig
    assert not (bin_dir / "guestpilot-agent-linux-x64").exists()


def test_binary_not_in_the_release_points_at_the_build_script(release):
    with pytest.raises(utm.UtmError, match="build_agent"):
        guest.binary("guestpilot-agent-linux-arm64")


def test_uninstall_linux_removes_unit_firewall_and_files(linux):
    assert guest.uninstall_helper("vm").startswith("uninstalled")
    script = [a[2] for a in linux["argv"] if a[:2] == ["/bin/sh", "-c"]][-1]
    for part in ("ufw delete allow", "--remove-rich-rule", "systemctl disable --now guestpilot-agent", "/etc/systemd/system/guestpilot-agent.service", "daemon-reload", "pkill -x guestpilot-agent", "rm -rf /var/lib/guestpilot"):
        assert part in script


def test_uninstall_windows_removes_task_rule_and_folder(linux, monkeypatch):
    monkeypatch.setattr(guest, "is_windows", lambda vm: True)
    guest._conn["vm"] = ("1.2.3.4", "t", "fp")
    assert guest.uninstall_helper("vm").startswith("uninstalled")
    argv = linux["argv"][-1]
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = base64.b64decode(argv[4]).decode("utf-16-le")
    for part in (
        "Unregister-ScheduledTask -TaskName 'guestpilot-agent'",
        "Remove-NetFirewallRule",
        "Stop-Process -Name guestpilot-agent",
        "ReparsePoint",
        r"[IO.Directory]::Delete('C:\ProgramData\guestpilot', $false)",
        r'cmd /c rd /s /q "C:\ProgramData\guestpilot"',
    ):
        assert part in script
    assert "Remove-Item -Recurse" not in script
    assert "vm" not in guest._conn


def test_uninstall_failure_is_reported(linux, monkeypatch):
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(1, "", "boom", False))
    with pytest.raises(utm.UtmError, match="uninstall failed"):
        guest.uninstall_helper("vm")


@pytest.mark.parametrize("xkb, expected", [({"layout": "de,us", "variant": "nodeadkeys,"}, "de"), ({"layout": "us", "variant": ""}, "en-us")])
def test_detect_prefers_the_helper_xkb(linux, monkeypatch, xkb, expected):
    monkeypatch.setattr(guest, "call", lambda vm, method, path, **k: {"xkb": xkb})
    assert guest.detect("vm")[0] == expected
    assert not any(a[:2] == ["/bin/sh", "-c"] for a in linux["argv"])  # localectl not consulted


def test_detect_falls_back_to_localectl_without_xkb(linux, monkeypatch):
    monkeypatch.setattr(guest, "call", lambda vm, method, path, **k: {})
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0, "X11 Layout: fr\n", "", False))
    assert guest.detect("vm")[0] == "fr"


def test_install_linux_ignores_a_failing_legacy_uninstall(linux, monkeypatch):
    def execute(vm, argv, timeout=60):
        if argv[0] == "uname":
            return utm.ExecResult(0, "aarch64\n", "", False)
        return utm.ExecResult(1 if "utm-mcp" in " ".join(argv) else 0, "" if "utm-mcp" in " ".join(argv) else "ok\n", "", False)

    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "_verify_binary", lambda *a, **k: None)
    monkeypatch.setattr(guest, "_pin_installed", lambda vm: None)
    assert guest.install_helper("vm").startswith("installed")


def test_install_windows_removes_the_old_agent_first_and_ignores_its_failure(linux, monkeypatch, tmp_path):
    (tmp_path / "guestpilot-agent-x64.exe").write_bytes(b"MZ")
    scripts = []

    def execute(vm, argv, timeout=60):
        assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
        script = base64.b64decode(argv[4]).decode("utf-16-le")
        scripts.append(script)
        if "Architecture" in script:
            return utm.ExecResult(0, "9", "", False)
        return utm.ExecResult(1 if "utm-mcp" in script else 0, "ok", "boom", False)

    monkeypatch.setattr(guest, "is_windows", lambda vm: True)
    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "_verify_binary", lambda *a, **k: None)
    monkeypatch.setattr(guest, "_pin_installed", lambda vm: None)
    assert guest.install_helper("vm").startswith("installed")
    legacy = next(i for i, x in enumerate(scripts) if "Unregister-ScheduledTask -TaskName 'utm-mcp-helper'" in x)
    prepare = next(i for i, x in enumerate(scripts) if "WriteAllText" in x)
    assert legacy < prepare and "Stop-Process -Name utm-helper" in scripts[legacy] and "-DisplayName utm-helper" in scripts[legacy]
