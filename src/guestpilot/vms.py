"""The VM layer every caller uses: one `Backend` per hypervisor (UTM on this Mac, libvirt hosts).

`find` resolves a name or UUID (or `name@label`) across every backend; the module functions
then dispatch to the backend that owns the VM, so callers never know which one it is.
"""

import base64
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit


def env(name: str) -> str | None:
    """GUESTPILOT_<name>, else the pre-rename UTM_MCP_<name>."""
    # shortcut: UTM_MCP_* fallback, remove after the next release
    return os.environ.get(f"GUESTPILOT_{name}") or os.environ.get(f"UTM_MCP_{name}")


class VmError(RuntimeError):
    pass


@dataclass
class Vm:
    id: str
    name: str
    status: str
    backend: str
    host: str = "utm"  # the owning backend's label: "utm", or a libvirt host / "local"


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool


class Backend(Protocol):
    label: str
    qmp_needs_setup: bool

    def closed(self) -> bool: ...  # True: list_vms would open the hypervisor's app
    def list_vms(self) -> list[Vm]: ...
    def start(self, vm: Vm) -> None: ...
    def stop(self, vm: Vm, method: str) -> None: ...
    def ips(self, vm: Vm) -> list[str]: ...
    def execute(self, vm: Vm, argv: list[str], timeout: float, input: str | None = None) -> ExecResult: ...
    def snapshots(self, vm: Vm, action: str, name: str) -> str: ...
    def qmp(self, vm: Vm, commands: list[tuple[str, dict]]) -> object: ...
    def screenshot_ppm(self, vm: Vm) -> bytes: ...
    def transfer(self, vm: Vm, local: Path, guest_path: str, upload: bool) -> int: ...
    def endpoint(self, vm: Vm, ip: str, port: int) -> tuple[str, int]: ...
    def peer_ip(self, vm: Vm, ip: str) -> str: ...


_BACKENDS: list[Backend] | None = None


def backends() -> list[Backend]:
    global _BACKENDS
    if _BACKENDS is None:
        from . import libvirt, utm  # here, not at the top: both import this module

        found: list[Backend] = []
        if sys.platform == "darwin" and Path("/Applications/UTM.app").exists():
            found.append(utm.UtmBackend())
        found += [libvirt.LibvirtBackend(u.strip()) for u in (env("LIBVIRT") or "").split(",") if u.strip()]
        labels = {}
        for b in found:
            if isinstance(b, libvirt.LibvirtBackend):
                u = urlsplit(b.uri)
                connection = f"{u.scheme}://{u.hostname or ''}{':' + str(u.port) if u.port else ''}{u.path}"
            else:
                connection = "UTM"
            if b.label in labels:
                raise VmError(f"duplicate backend label {b.label!r}: {labels[b.label]} and {connection}; configure connections with distinct labels")
            labels[b.label] = connection
        _BACKENDS = found
    return _BACKENDS


def check_snapshot(action: str, name: str) -> None:
    if action not in ("list", "create", "restore", "delete"):
        raise VmError("action must be list, create, restore or delete")
    if action != "list":
        if not name:
            raise VmError(f"{action} needs a snapshot name")
        if name.startswith("-"):
            raise VmError("snapshot name must not start with '-'")
        if any(unicodedata.category(c) == "Cc" for c in name):
            raise VmError("snapshot name must not contain control characters")


def check_stop(method: str) -> None:
    if method not in ("request", "force", "kill"):
        raise VmError("method must be request, force or kill")


def list_vms() -> list[Vm]:
    """Every VM. A closed app stays closed: one row without id or name says its VMs are missing."""
    found: list[Vm] = []
    for b in backends():
        if b.closed():
            found.append(Vm("", "", f"VMs not listed: app is closed (vm_start <name>@{b.label} opens it)", b.label, b.label))
        else:
            found += b.list_vms()
    return found


def find(ref: str) -> Vm:
    pool = backends()
    only = None
    if "@" in ref:  # name@label picks the backend; a name that merely contains '@' falls through
        name, label = ref.rsplit("@", 1)
        only = [b for b in pool if b.label == label]
        if only:
            pool, ref = only, name
    hits: list[Vm] = []
    problems: list[str] = []
    for closed, b in sorted(((b.closed(), b) for b in pool), key=lambda p: p[0]):  # closed last: searching one opens its app
        if hits and closed:
            break
        try:
            hits += [v for v in b.list_vms() if ref in (v.name, v.id)]
        except VmError as e:  # one unreachable host must not hide the VMs of the others
            problems.append(f"{b.label}: {e}")
    if len(hits) > 1:
        raise VmError(f"{ref!r} matches several VMs; use one of: " + ", ".join(f"{v.name}@{v.host}" for v in hits))
    if hits:
        return hits[0]
    searched = ", ".join(b.label for b in pool) or "none configured"
    raise VmError(f"no virtual machine named or with id {ref!r} (searched: {searched})" + "".join(f"; {p}" for p in problems))


def backend_of(v: Vm) -> Backend:
    return next(b for b in backends() if b.label == v.host)


def start(vm: str) -> None:
    v = find(vm)
    backend_of(v).start(v)


def stop(vm: str, method: str = "request") -> None:
    check_stop(method)
    v = find(vm)
    backend_of(v).stop(v, method)


def ips(vm: str) -> list[str]:
    v = find(vm)
    return backend_of(v).ips(v)


def execute(vm: str, argv: list[str], timeout: float = 60, input: str | None = None) -> ExecResult:
    """Runs argv[0] with argv[1:] in the guest (as the guest agent's user) and waits for it; `input` goes to stdin."""
    if not argv:
        raise VmError("argv must name an executable")
    v = find(vm)
    return backend_of(v).execute(v, argv, timeout, input)


def run_powershell(vm: str, script: str, timeout: float = 60) -> ExecResult:
    """Runs a PowerShell script through the guest agent; -EncodedCommand keeps values off the command line."""
    enc = base64.b64encode(("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + script).encode("utf-16-le")).decode()
    return execute(vm, ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc], timeout)


def snapshots(vm: str, action: str, name: str = "") -> str:
    check_snapshot(action, name)
    v = find(vm)
    return backend_of(v).snapshots(v, action, name)


def qmp_run(vm: str, commands: list[tuple[str, dict]]) -> object:
    v = find(vm)
    return backend_of(v).qmp(v, commands)


def screenshot_ppm(vm: str) -> bytes:
    v = find(vm)
    return backend_of(v).screenshot_ppm(v)


def transfer(vm: str, local: Path, guest_path: str, upload: bool) -> int:
    """`upload` follows transfer.py: True means the local file receives the guest's (a pull)."""
    v = find(vm)
    return backend_of(v).transfer(v, local, guest_path, upload)


def endpoint(vm: str, ip: str, port: int) -> tuple[str, int]:
    v = find(vm)
    return backend_of(v).endpoint(v, ip, port)


def peer_ip(vm: str, ip: str) -> str:
    """The address the guest at `ip` sees helper connections come from: the firewall admits only it."""
    v = find(vm)
    return backend_of(v).peer_ip(v, ip)
