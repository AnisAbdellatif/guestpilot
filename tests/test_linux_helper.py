import pytest

from utm_mcp import guest, transfer, utm


@pytest.fixture
def linux(monkeypatch, tmp_path):
    seen = {"argv": [], "machine": "aarch64\n", "pushed": []}

    def execute(vm, argv, timeout=60):
        seen["argv"].append(argv)
        if argv[0] == "uname":
            return utm.ExecResult(0, seen["machine"], "", False)
        if argv[0] == "cat":
            return utm.ExecResult(*seen.get("cat", (0, "tok\n", "", False)))
        return utm.ExecResult(0, "ok\n", "", False)

    for name in ("utm-helper-linux-arm64", "utm-helper-linux-x64"):
        (tmp_path / name).write_bytes(b"elf")
    monkeypatch.setattr(utm, "execute", execute)
    monkeypatch.setattr(guest, "is_windows", lambda vm: False)
    monkeypatch.setattr(guest, "BIN", tmp_path)
    monkeypatch.setattr(transfer, "transfer", lambda vm, local, path, upload: seen["pushed"].append((local.name, path, upload)))
    monkeypatch.setattr(guest, "call", lambda vm, method, path, body=None, query=None, timeout=60: {"version": "0.4.0", "user": "xubuntu", "session": "active"})
    return seen


def test_connect_reads_the_linux_token_file(linux, monkeypatch):
    monkeypatch.setattr(transfer, "guest_ipv4", lambda vm: "10.0.0.5")
    assert guest._connect("vm") == ("10.0.0.5", "tok")
    assert linux["argv"] == [["cat", "/var/lib/utm-mcp/token"]]


def test_connect_without_a_token_says_to_install(linux):
    linux["cat"] = (1, "", "No such file", False)
    with pytest.raises(guest.HelperError, match="not installed"):
        guest._connect("vm")


@pytest.mark.parametrize("machine, binary", [("aarch64\n", "utm-helper-linux-arm64"), ("x86_64\n", "utm-helper-linux-x64")])
def test_install_picks_the_arch_binary_and_keeps_the_token_out_of_argv(linux, machine, binary):
    linux["machine"] = machine
    out = guest.install_helper("vm")
    assert out == "installed: helper 0.4.0 as root, user xubuntu, session active"
    assert linux["pushed"] == [(binary, "/var/lib/utm-mcp/utm-helper", False)]
    scripts = [a[2] for a in linux["argv"] if a[:2] == ["/bin/sh", "-c"]]
    assert len(scripts) == 2
    assert "/dev/urandom" in scripts[0] and "> /var/lib/utm-mcp/token" in scripts[0]
    assert "ExecStart=/var/lib/utm-mcp/utm-helper --supervise" in scripts[1] and "Restart=always" in scripts[1]
    # the token is made inside the guest: nothing sent to it can contain a hex token
    assert not any(len(tok) >= 32 and set(tok) <= set("0123456789abcdef") for a in linux["argv"] for tok in " ".join(a).split())


def test_install_rejects_other_architectures(linux):
    linux["machine"] = "riscv64\n"
    with pytest.raises(utm.UtmError, match="riscv64"):
        guest.install_helper("vm")
    assert linux["pushed"] == []


def test_install_needs_the_built_binary(linux, monkeypatch, tmp_path):
    monkeypatch.setattr(guest, "BIN", tmp_path / "empty")
    with pytest.raises(utm.UtmError, match="build_helper"):
        guest.install_helper("vm")


def test_install_reports_a_failing_prepare(linux, monkeypatch):
    monkeypatch.setattr(utm, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0 if argv[0] == "uname" else 1, "aarch64" if argv[0] == "uname" else "", "mkdir: denied", False))
    with pytest.raises(utm.UtmError, match="preparing the guest failed"):
        guest.install_helper("vm")
