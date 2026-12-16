"""Tooling contracts: all infrastructure/build commands are fake, HOME is disposable."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from helpers import posix_only

pytestmark = posix_only

ROOT = Path(__file__).resolve().parents[1]
NAME = "devbox-linux"
UUID = "11111111-2222-4333-8444-555555555555"
NAMES = (
    "guestpilot-agent-arm64.exe", "guestpilot-agent-x64.exe",
    "guestpilot-agent-linux-arm64", "guestpilot-agent-linux-x64",
    "guestpilot-agent-macos-arm64", "guestpilot-agent-macos-x64",
)
FAKE = r'''
import json, os, pathlib, stat, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
root = pathlib.Path(os.environ["FAKE_ROOT"])
with (root / "calls").open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
state_path = root / "state.json"
s = json.loads(state_path.read_text())
def save(): state_path.write_text(json.dumps(s))
def die(): sys.exit(9)
if name == "stat":
    p = pathlib.Path(args[-1])
    st = p.stat()
    fmt = args[-2]
    if fmt == "%a": print(oct(stat.S_IMODE(st.st_mode))[2:])
    elif fmt == "%s": print(st.st_size)
    else: print(f"{st.st_dev}:{st.st_ino}:{int(getattr(st, 'st_birthtime', 0))}")
elif name == "virsh":
    cmd = args[0]
    if cmd == s.get("fail"): die()
    if cmd == "list":
        print("\n".join(d["uuid"] if "--uuid" in args else n for n, d in s["domains"].items()))
    elif cmd == "vol-list": print("\n".join(s["volumes"]))
    elif cmd == "vol-create-as":
        n = args[2]
        if n in s["volumes"]: die()
        p = root / n
        p.write_bytes(b"disk")
        s["volumes"][n] = str(p)
        save()
    elif cmd in ("vol-key", "vol-path"):
        print(s["volumes"][args[1]])
    elif cmd == "vol-upload": pass
    elif cmd == "domuuid": print(s["domains"][args[1]]["uuid"])
    elif cmd == "domstate": print(next(d["state"] for d in s["domains"].values() if d["uuid"] == args[1]))
    elif cmd == "destroy":
        next(d for d in s["domains"].values() if d["uuid"] == args[1])["state"] = "shut off"
        save()
    elif cmd == "undefine":
        n = next(n for n, d in s["domains"].items() if d["uuid"] == args[1])
        del s["domains"][n]
        save()
    elif cmd == "vol-delete":
        n = next(n for n, p in s["volumes"].items() if p == args[1])
        pathlib.Path(s["volumes"].pop(n)).unlink()
        save()
    else: raise AssertionError(args)
elif name == "ssh-keygen":
    p = pathlib.Path(args[args.index("-f") + 1])
    if p.exists(): die()
    p.write_text("fresh private key")
    p.with_suffix(".pub").write_text("ssh-ed25519 fake")
elif name == "curl": pathlib.Path(args[args.index("-o") + 1]).write_bytes(b"image")
elif name == "uname": print("Darwin")
elif name == "security": pass
elif name == "cargo":
    if "--target" in args:
        targets = [args[i + 1] for i, a in enumerate(args) if a == "--target"]
        for target in targets:
            out = pathlib.Path(os.environ["CARGO_TARGET_DIR"]) / target / "release"
            out.mkdir(parents=True, exist_ok=True)
            (out / ("guestpilot-agent.exe" if "windows" in target else "guestpilot-agent")).write_bytes(b"binary")
elif name == "rustup": pass
else: raise AssertionError((name, args))
'''


@pytest.fixture
def fake(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("virsh", "ssh-keygen", "curl", "stat", "uname", "security", "cargo", "rustup"):
        path = tools / name
        path.write_text(f"#!{sys.executable}\n" + FAKE)
        path.chmod(0o755)
    env = {**os.environ, "HOME": str(home), "PATH": f"{tools}:/usr/bin:/bin", "FAKE_ROOT": str(tmp_path)}
    (tmp_path / "state.json").write_text(json.dumps({"domains": {}, "volumes": {}}))
    return Harness(tmp_path, home, env)


class Harness:
    def __init__(self, root, home, env):
        self.root, self.home, self.env = root, home, env
        self.work = home / "vm" / NAME

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def update(self, **kw):
        (self.root / "state.json").write_text(json.dumps({**self.state(), **kw}))

    def calls(self):
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def destructive(self):
        return [c for c in self.calls() if c[:2] in (["virsh", "destroy"], ["virsh", "undefine"], ["virsh", "vol-delete"])]

    def run(self, action, **env):
        return subprocess.run(["bash", str(ROOT / "scripts/devbox-linux.sh"), action], env={**self.env, **env}, text=True, capture_output=True)

    def owned(self, domain=True):
        self.work.mkdir(parents=True, mode=0o700)
        (self.work / "owner").write_text(f"guestpilot-deskbox-v1 {NAME}\n")
        (self.work / "id_ed25519").write_text("private")
        volumes = {}
        for slot, n in (("base", f"{NAME}-base.qcow2"), ("disk", f"{NAME}.qcow2")):
            path = self.root / n
            path.write_bytes(b"disk")
            st = path.stat()
            identity = f"{st.st_dev}:{st.st_ino}:{int(getattr(st, 'st_birthtime', 0))}"
            (self.work / f"{slot}.volume").write_text(f"{n}\n{path}\n{identity}\n")
            volumes[n] = str(path)
        self.update(volumes=volumes)
        if domain:
            (self.work / "domain.uuid").write_text(UUID + "\n")
            self.update(domains={NAME: {"uuid": UUID, "state": "running"}})


@pytest.mark.parametrize("name", ["", ".", "..", "../other", "a/b", "/tmp/a", "-x", ".hidden", "bad name", "a.b"])
@pytest.mark.parametrize("action", ["create", "destroy"])
def test_invalid_names_touch_nothing(fake, name, action):
    assert fake.run(action, DEVBOX_LINUX_NAME=name).returncode != 0
    assert fake.calls() == []
    assert list(fake.home.iterdir()) == []


@pytest.mark.parametrize("collision", ["domain", "base", "disk", "connection"])
def test_create_requires_verified_absence(fake, collision):
    if collision == "domain": fake.update(domains={NAME: {"uuid": UUID, "state": "running"}})
    elif collision == "connection": fake.update(fail="list")
    else: fake.update(volumes={f"{NAME}{'-base' if collision == 'base' else ''}.qcow2": "preexisting"})
    assert fake.run("create").returncode != 0
    assert not fake.work.exists()
    assert not fake.destructive()
    assert not any(c[0] == "ssh-keygen" or c[:2] == ["virsh", "vol-create-as"] for c in fake.calls())


def test_ssh_key_survives_destroy(fake):
    fake.owned()
    ssh = fake.home / ".ssh"
    ssh.mkdir()
    for suffix in ("", ".pub"):
        (ssh / (NAME + suffix)).write_text("existing key")
    result = fake.run("destroy")
    assert result.returncode == 0, result.stderr
    assert not fake.work.exists()
    assert all(p.read_text() == "existing key" for p in ssh.iterdir())
    assert fake.state()["domains"] == fake.state()["volumes"] == {}


@pytest.mark.parametrize("change", ["legacy", "unknown-domain", "domain", "renamed", "volume", "inode", "symlink", "parent-symlink", "marker-symlink", "public-directory", "check-failure"])
def test_unknown_or_changed_owner_has_no_destructive_calls(fake, change):
    fake.owned()
    if change == "legacy": (fake.work / "owner").unlink()
    elif change == "unknown-domain": (fake.work / "domain.uuid").unlink()
    elif change == "domain": fake.update(domains={NAME: {"uuid": "99999999-2222-4333-8444-555555555555", "state": "running"}})
    elif change == "renamed": fake.update(domains={"renamed": {"uuid": UUID, "state": "running"}})
    elif change == "volume":
        state = fake.state()
        state["volumes"][f"{NAME}.qcow2"] = str(fake.root / f"{NAME}-base.qcow2")
        fake.update(**state)
    elif change == "inode":
        path = fake.root / f"{NAME}.qcow2"
        path.rename(path.with_suffix(".old"))
        path.write_bytes(b"replacement")
    elif change == "symlink":
        fake.work.rename(fake.work.with_name("other"))
        fake.work.symlink_to(fake.work.with_name("other"), target_is_directory=True)
    elif change == "parent-symlink":
        (fake.home / "vm").rename(fake.home / "other")
        (fake.home / "vm").symlink_to(fake.home / "other", target_is_directory=True)
    elif change == "marker-symlink":
        owner = fake.work / "owner"
        owner.rename(fake.root / "owner")
        owner.symlink_to(fake.root / "owner")
    elif change == "public-directory": fake.work.chmod(0o755)
    else: fake.update(fail="vol-list")
    result = fake.run("destroy")
    assert result.returncode != 0, result.stdout
    assert fake.work.exists()
    assert not fake.destructive()


def test_partial_create_cleans_only_recorded_resources(fake):
    fake.update(fail="vol-upload")
    result = fake.run("create")
    assert result.returncode != 0
    assert (fake.work / "base.volume").is_file()
    assert (fake.work / "id_ed25519").read_text() == "fresh private key"
    result = fake.run("destroy")
    assert result.returncode == 0, result.stderr
    assert fake.destructive() == [["virsh", "vol-delete", str(fake.root / f"{NAME}-base.qcow2"), "--pool", "default"]]
    assert not fake.work.exists()


@pytest.mark.parametrize("pending", [False, True])
def test_partial_create_never_adopts_later_resource(fake, pending):
    fake.update(fail="vol-upload")
    assert fake.run("create").returncode != 0
    if pending: (fake.work / "disk.pending").touch()
    path = fake.root / f"{NAME}.qcow2"
    path.write_bytes(b"not ours")
    fake.update(volumes={**fake.state()["volumes"], path.name: str(path)})
    assert fake.run("destroy").returncode != 0
    assert path.read_bytes() == b"not ours"
    assert not fake.destructive()


@pytest.mark.parametrize("failure", ["destroy", "undefine", "vol-delete"])
def test_failed_teardown_preserves_state_for_retry(fake, failure):
    fake.owned()
    fake.update(fail=failure)
    assert fake.run("destroy").returncode != 0
    assert (fake.work / "owner").is_file()
    assert (fake.work / "id_ed25519").read_text() == "private"
    fake.update(fail=None)
    result = fake.run("destroy")
    assert result.returncode == 0, result.stderr
    assert not fake.work.exists()


@pytest.mark.parametrize("condition", ["complete", "missing", "extra", "empty", "symlink", "stale-manifest"])
def test_release_manifest_exact_nonempty_set(tmp_path, condition):
    spec = importlib.util.spec_from_file_location("release_manifest", ROOT / "scripts/release_manifest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in NAMES: (tmp_path / name).write_bytes(name.encode())
    if condition == "missing": (tmp_path / NAMES[0]).unlink()
    elif condition == "extra": (tmp_path / "guestpilot-agent-old").write_bytes(b"stale")
    elif condition == "empty": (tmp_path / NAMES[0]).write_bytes(b"")
    elif condition == "symlink":
        (tmp_path / NAMES[0]).unlink()
        (tmp_path / NAMES[0]).symlink_to(tmp_path / NAMES[1])
    elif condition == "stale-manifest": (tmp_path / "SHA256SUMS").touch()
    if condition == "complete":
        module.manifest(tmp_path)
        assert (tmp_path / "SHA256SUMS").read_text().splitlines() == [
            f"{hashlib.sha256(n.encode()).hexdigest()}  {n}" for n in NAMES
        ]
    else:
        with pytest.raises(ValueError): module.manifest(tmp_path)


@pytest.mark.parametrize("family,targets", [("linux-windows", ("windows-msvc", "linux-musl")), ("macos", ("apple-darwin",)), ("all", ("windows-msvc", "linux-musl", "apple-darwin"))])
def test_build_target_families_use_only_expected_targets(fake, family, targets):
    import shutil
    repo = fake.root / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "agent").mkdir()
    script = repo / "scripts/build_agent.sh"
    shutil.copyfile(ROOT / "scripts/build_agent.sh", script)
    result = subprocess.run(["sh", str(script), family], env=fake.env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    binaries = list((repo / "src/guestpilot/bin").iterdir())
    expected = [n for n in NAMES if (family == "all" or ("macos" in n) == (family == "macos"))]
    assert sorted(p.name for p in binaries) == sorted(expected)
    for call in fake.calls():
        if call[0] == "cargo":
            assert all(any(t in call[i + 1] for t in targets) for i, a in enumerate(call) if a == "--target")


def test_shell_syntax_and_workflow_contract():
    for shell, file in (("bash", "devbox-linux.sh"), ("sh", "build_agent.sh")):
        subprocess.run([shell, "-n", str(ROOT / "scripts" / file)], check=True)
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    assert workflow.count("contents: write") == 1
    assert "needs: [linux-windows, macos]" in workflow
    assert "scripts/build_agent.sh linux-windows" in workflow
    assert "scripts/build_agent.sh macos" in workflow
    assert "scripts/release_manifest.py release-binaries" in workflow
    publish = workflow.split('gh release create "$GITHUB_REF_NAME"')[1]
    assert "*" not in publish
    assert all(f"release-binaries/{name}" in publish for name in (*NAMES, "SHA256SUMS"))
