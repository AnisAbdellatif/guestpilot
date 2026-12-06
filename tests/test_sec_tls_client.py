import base64
import hashlib
import http.server
import json
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from guestpilot import guest, macsign, transfer, utm, vms
from helpers import assert_private

FIXTURES = Path(__file__).parent / "fixtures"
CERT_PATH = FIXTURES / "helper-cert.pem"
KEY_PATH = FIXTURES / "helper-key.pem"
FIXTURE_CERT_PEM = CERT_PATH.read_text()
FIXTURE_FP = hashlib.sha256(ssl.PEM_cert_to_DER_cert(FIXTURE_CERT_PEM)).hexdigest()


@pytest.fixture
def tls_server(monkeypatch):
    """Local TLS helper stand-in on 127.0.0.1:0 using the test cert/key fixture."""
    state = {"token": "tok1", "fp": FIXTURE_FP, "seen": [], "connects": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            auth = self.headers.get("Authorization")
            state["seen"].append((self.command, self.path, auth))
            if auth != f"Bearer {state['token']}":
                body = b'{"error":"unauthorized"}'
                self.send_response(401)
            else:
                body = b'{"ok":true}'
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            pass

    srv = Server(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(CERT_PATH), str(KEY_PATH))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(guest, "PORT", srv.server_port)

    def connect(vm):
        state["connects"] += 1
        return "127.0.0.1", state["token"], state["fp"]

    monkeypatch.setattr(guest, "_connect", connect)
    guest._conn.clear()
    try:
        yield state
    finally:
        srv.shutdown()
        srv.server_close()
        guest._conn.clear()


def test_tls_pinned_fingerprint_succeeds_and_sends_bearer_token(tls_server):
    assert guest.call("vm", "GET", "/info") == {"ok": True}
    assert tls_server["seen"] == [("GET", "/info", "Bearer tok1")]


def test_tls_wrong_fingerprint_fails_before_sending_request(tls_server):
    tls_server["fp"] = "0" * 64
    with pytest.raises(guest.HelperError, match="not this VM's helper"):
        guest.call("vm", "GET", "/info")
    assert tls_server["connects"] == 2
    assert tls_server["seen"] == []


def test_tls_pin_mismatch_re_reads_on_first_attempt_and_recovers(tls_server, monkeypatch):
    replies = iter([("127.0.0.1", "tok1", "0" * 64), ("127.0.0.1", "tok1", FIXTURE_FP)])
    monkeypatch.setattr(guest, "_connect", lambda vm: next(replies))
    assert guest.call("vm", "GET", "/info") == {"ok": True}
    assert tls_server["seen"] == [("GET", "/info", "Bearer tok1")]


def test_pin_fresh_does_not_rotate(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    guest._set_pin("uuid-1", FIXTURE_FP)
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", "vm1", "started", "qemu"))
    monkeypatch.setattr(guest, "_read_secrets", lambda vm: ("tok1", FIXTURE_FP))
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    monkeypatch.setattr(guest, "_rotate", lambda vm: pytest.fail("must not rotate"))

    assert guest._connect("vm1") == ("10.0.0.5", "tok1", FIXTURE_FP)


@pytest.mark.parametrize(
    "initial_pins",
    [
        {},  # unpinned UUID (or pre-pinning helper)
        {"uuid-other": FIXTURE_FP},  # clone sharing original VM's cert
        {"uuid-1": FIXTURE_FP, "uuid-other": FIXTURE_FP},  # duplicate pin across UUIDs
    ],
)
def test_pin_missing_or_shared_rotates_once_and_pins_new_fp(monkeypatch, tmp_path, initial_pins):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    if initial_pins:
        (tmp_path / "helper-pins.json").write_text(json.dumps(initial_pins))
    new_fp = "a" * 64
    secrets = iter([("tok-old", FIXTURE_FP), ("tok-new", new_fp)])
    rotations = []
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", "vm1", "started", "qemu"))
    monkeypatch.setattr(guest, "_read_secrets", lambda vm: next(secrets))
    monkeypatch.setattr(guest, "_rotate", lambda vm: rotations.append(vm))
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")

    assert guest._connect("vm1") == ("10.0.0.5", "tok-new", new_fp)
    assert rotations == ["vm1"]
    pins_file = tmp_path / "helper-pins.json"
    assert_private(pins_file)
    assert json.loads(pins_file.read_text())["uuid-1"] == new_fp
    if "uuid-other" in initial_pins:
        assert json.loads(pins_file.read_text())["uuid-other"] == FIXTURE_FP


def test_corrupt_pin_file_treated_as_empty_and_replaced(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    (tmp_path / "helper-pins.json").write_text("{corrupt")
    assert guest._load_pins() == {}

    new_fp = "b" * 64
    secrets = iter([("tok1", FIXTURE_FP), ("tok2", new_fp)])
    rotations = []
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", "vm1", "started", "qemu"))
    monkeypatch.setattr(guest, "_read_secrets", lambda vm: next(secrets))
    monkeypatch.setattr(guest, "_rotate", lambda vm: rotations.append(vm))
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")

    assert guest._connect("vm1") == ("10.0.0.5", "tok2", new_fp)
    assert rotations == ["vm1"]
    assert json.loads((tmp_path / "helper-pins.json").read_text()) == {"uuid-1": new_fp}


@pytest.mark.parametrize("os_kind", ["windows", "linux", "macos"])
def test_install_pins_cert_without_rotating(monkeypatch, tmp_path, os_kind):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    exe = tmp_path / "helper"
    exe.write_bytes(b"bin")
    monkeypatch.setattr(guest, "is_mac", lambda vm: os_kind == "macos")
    monkeypatch.setattr(guest, "is_windows", lambda vm: os_kind == "windows")
    monkeypatch.setattr(guest, "binary", lambda name: exe)
    monkeypatch.setattr(macsign, "signed_copy", lambda src: src)
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-install", vm, "started", "apple" if os_kind == "macos" else "qemu"))
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    monkeypatch.setattr(transfer, "host_ip_facing", lambda ip: "10.0.0.1")
    monkeypatch.setattr(vms, "transfer", lambda *a, **k: 3)
    monkeypatch.setattr(guest, "_verify_binary", lambda *a, **k: None)
    monkeypatch.setattr(guest, "_await_helper", lambda vm, who: f"installed as {who}")
    monkeypatch.setattr(guest, "_rotate", lambda vm: pytest.fail("fresh install must not rotate"))

    def fake_exec(vm, argv, timeout=60):
        if argv[0] == "uname":
            return utm.ExecResult(0, "aarch64\n" if os_kind == "linux" else "arm64\n", "", False)
        if argv[:2] == ["sh", "-c"] and "printf" in argv[2]:
            return utm.ExecResult(0, "/Users/macos", "", False)
        if argv[-1].endswith("token") or (argv[0] == "sh" and "token" in argv[2]):
            return utm.ExecResult(0, "tok1\n", "", False)
        if argv[-1].endswith("cert.pem") or (argv[0] == "sh" and "cert.pem" in argv[2]):
            return utm.ExecResult(0, FIXTURE_CERT_PEM, "", False)
        if argv[0] == "powershell.exe":
            assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
            script = base64.b64decode(argv[4]).decode("utf-16-le")
            if "Win32_Processor" in script:
                return utm.ExecResult(0, "12\n", "", False)
            return utm.ExecResult(0, "ok\n", "", False)
        return utm.ExecResult(0, "ok\n", "", False)

    monkeypatch.setattr(vms, "execute", fake_exec)
    out = guest.install_helper("vm-name")
    assert out.startswith("installed as ")
    assert json.loads((tmp_path / "helper-pins.json").read_text()) == {"uuid-install": FIXTURE_FP}


def test_uninstall_removes_only_that_vms_pin(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    guest._set_pin("uuid-1", "a" * 64)
    guest._set_pin("uuid-2", "b" * 64)
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", "vm1", "started", "qemu"))
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
    monkeypatch.setattr(guest, "is_windows", lambda vm: False)
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0, "ok\n", "", False))

    assert guest.uninstall_helper("vm1").startswith("uninstalled")
    assert json.loads((tmp_path / "helper-pins.json").read_text()) == {"uuid-2": "b" * 64}


@pytest.mark.parametrize(
    "os_kind, expected_tok_argv, expected_cert_argv",
    [
        ("windows", ["cmd.exe", "/c", "type", r"C:\ProgramData\guestpilot\token"], ["cmd.exe", "/c", "type", r"C:\ProgramData\guestpilot\cert.pem"]),
        ("linux", ["cat", "/var/lib/guestpilot/token"], ["cat", "/var/lib/guestpilot/cert.pem"]),
        ("macos", ["sh", "-c", 'cat "$HOME/Library/Application Support/guestpilot/token"'], ["sh", "-c", 'cat "$HOME/Library/Application Support/guestpilot/cert.pem"']),
    ],
)
def test_read_secrets_per_os_argv_and_errors(monkeypatch, os_kind, expected_tok_argv, expected_cert_argv):
    monkeypatch.setattr(guest, "is_mac", lambda vm: os_kind == "macos")
    monkeypatch.setattr(guest, "is_windows", lambda vm: os_kind == "windows")
    seen = []

    def fake_exec(vm, argv, timeout=15):
        seen.append(argv)
        if argv == expected_tok_argv:
            return utm.ExecResult(0, "tok-secret\n", "", False)
        return utm.ExecResult(0, FIXTURE_CERT_PEM.replace("\n", "\r\n" if os_kind == "windows" else "\n"), "", False)

    monkeypatch.setattr(vms, "execute", fake_exec)
    tok, fp = guest._read_secrets("vm")
    assert (tok, fp) == ("tok-secret", FIXTURE_FP)
    assert seen == [expected_tok_argv, expected_cert_argv]

    # Missing token
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=15: utm.ExecResult(1, "", "missing", False))
    with pytest.raises(guest.HelperError, match="helper not installed"):
        guest._read_secrets("vm")

    # Missing or unparseable cert
    for bad_cert in ("", "not-a-cert", "-----BEGIN CERTIFICATE-----\n!!!\n-----END CERTIFICATE-----\n"):
        monkeypatch.setattr(
            vms,
            "execute",
            lambda vm, argv, timeout=15, c=bad_cert: utm.ExecResult(0, "tok-secret\n", "", False)
            if argv == expected_tok_argv
            else utm.ExecResult(0 if c else 1, c, "", False),
        )
        with pytest.raises(guest.HelperError, match="no TLS certificate yet"):
            guest._read_secrets("vm")


@pytest.mark.parametrize("os_kind", ["windows", "linux", "macos"])
def test_rotate_runs_os_script_and_polls_until_fp_changes(monkeypatch, os_kind):
    monkeypatch.setattr(guest, "is_mac", lambda vm: os_kind == "macos")
    monkeypatch.setattr(guest, "is_windows", lambda vm: os_kind == "windows")
    calls = []
    monkeypatch.setattr(
        vms,
        "execute",
        lambda vm, argv, timeout=60: calls.append(argv) or utm.ExecResult(0, "ok\n", "", False),
    )
    reads = iter([
        ("tok1", "1" * 64),
        guest.HelperError("still starting"),
        ("tok1", "1" * 64),
        ("tok2", "2" * 64),
    ])

    def fake_read(vm):
        val = next(reads)
        if isinstance(val, Exception):
            raise val
        return val

    monkeypatch.setattr(guest, "_read_secrets", fake_read)
    monkeypatch.setattr(guest.time, "sleep", lambda _: None)

    guest._rotate("vm")
    assert len(calls) == 1
    if os_kind == "windows":
        assert calls[0][:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
        cmd_text = base64.b64decode(calls[0][4]).decode("utf-16-le")
        assert "RandomNumberGenerator" in cmd_text and "Start-ScheduledTask" in cmd_text
    else:
        cmd_text = " ".join(calls[0])
        if os_kind == "linux":
            assert "systemctl stop" in cmd_text and "systemctl start" in cmd_text
        else:
            assert "launchctl kickstart -k" in cmd_text
    assert "cert.pem" in cmd_text and "key.pem" in cmd_text and "token" in cmd_text


def test_rotate_timeout_raises_helper_error(monkeypatch):
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
    monkeypatch.setattr(guest, "is_windows", lambda vm: False)
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0, "ok\n", "", False))
    monkeypatch.setattr(guest, "_read_secrets", lambda vm: ("tok1", "1" * 64))
    t = [0.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(guest.time, "sleep", lambda s: t.__setitem__(0, t[0] + s))

    with pytest.raises(guest.HelperError, match="timed out: call vm_helper_install"):
        guest._rotate("vm")


def test_macsign_developer_id_binary_returned_unchanged(monkeypatch, tmp_path):
    state = tmp_path / "state"
    monkeypatch.setattr(utm, "STATE_DIR", state)
    src = tmp_path / "guestpilot-agent-macos-arm64"
    src.write_bytes(b"macho")
    seen = []

    def fake_run(cmd, capture_output=True, text=True):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="Authority=Developer ID Application: Test\n")

    monkeypatch.setattr(macsign.subprocess, "run", fake_run)
    assert macsign.signed_copy(src) == src
    assert seen == [["codesign", "-dvv", str(src)]]
    assert not state.exists()


def test_macsign_creates_identity_0600_password_and_hardened_runtime_copy(monkeypatch, tmp_path):
    state = tmp_path / "state"
    monkeypatch.setattr(utm, "STATE_DIR", state)
    src = tmp_path / "guestpilot-agent-macos-arm64"
    src.write_bytes(b"macho-payload")
    seen = []

    def fake_run(cmd, capture_output=True, text=True):
        seen.append(cmd)
        if cmd[:2] == ["codesign", "-dvv"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="code object is not signed at all\n")
        if cmd[:2] == ["security", "find-identity"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="  0 identities found\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(macsign.subprocess, "run", fake_run)
    copy = macsign.signed_copy(src)
    try:
        assert copy != src and copy.parent == state and copy.read_bytes() == b"macho-payload"
        pass_file = state / "sign.keychain-pass"
        assert_private(pass_file)
        assert len(pass_file.read_text()) == 64

        kc = str(state / "sign.keychain-db")
        assert any(c[0] == "/usr/bin/openssl" and c[1] == "req" for c in seen)
        assert any(c[0] == "/usr/bin/openssl" and c[1] == "pkcs12" for c in seen)
        codesign_call = next(c for c in seen if c[0] == "codesign" and "--force" in c)
        assert "--options" in codesign_call and codesign_call[codesign_call.index("--options") + 1] == "runtime"
        assert "--keychain" in codesign_call and codesign_call[codesign_call.index("--keychain") + 1] == kc
        assert codesign_call[-1] == str(copy)
    finally:
        copy.unlink(missing_ok=True)


def test_macsign_reuses_existing_identity_and_password(monkeypatch, tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / "sign.keychain-pass").write_text("existing-pw")
    monkeypatch.setattr(utm, "STATE_DIR", state)
    src = tmp_path / "guestpilot-agent-macos-x64"
    src.write_bytes(b"macho")
    seen = []

    def fake_run(cmd, capture_output=True, text=True):
        seen.append(cmd)
        if cmd[:2] == ["codesign", "-dvv"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="Signature=adhoc\n")
        if cmd[:2] == ["security", "find-identity"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='  1) ABC "guestpilot-agent"\n', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(macsign.subprocess, "run", fake_run)
    copy = macsign.signed_copy(src)
    try:
        assert not any(c[0] == "/usr/bin/openssl" for c in seen)
        assert not any(c[:2] == ["security", "create-keychain"] for c in seen)
        assert ["security", "unlock-keychain", "-p", "existing-pw", str(state / "sign.keychain-db")] in seen
        assert copy.read_bytes() == b"macho"
    finally:
        copy.unlink(missing_ok=True)


def test_macsign_failure_raises_utm_error_and_removes_copy(monkeypatch, tmp_path):
    state = tmp_path / "state"
    monkeypatch.setattr(utm, "STATE_DIR", state)
    src = tmp_path / "guestpilot-agent-macos-arm64"
    src.write_bytes(b"macho")

    def fake_run(cmd, capture_output=True, text=True):
        if cmd[:2] == ["codesign", "-dvv"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not signed")
        if cmd[:2] == ["security", "find-identity"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="1) ABC \"guestpilot-agent\"\n", stderr="")
        if cmd[:2] == ["codesign", "--force"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad mach-o")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(macsign.subprocess, "run", fake_run)
    with pytest.raises(utm.UtmError, match="host-side signing failed: codesign: bad mach-o"):
        macsign.signed_copy(src)
    assert [p for p in state.iterdir() if p.name.startswith("guestpilot-agent-macos-arm64")] == []
