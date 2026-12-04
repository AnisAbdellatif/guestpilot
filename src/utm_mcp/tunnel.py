"""SSH port forwards from this Mac to a guest, as seen from a remote libvirt host.

A guest on a remote host sits on that host's private network; the helper's HTTP port is only
reachable by hopping through the host, so each (host, guest ip, port) gets one `ssh -L`.
"""

import atexit
import socket
import subprocess
import threading
import time

from .vms import VmError

_forwards: dict[tuple[str, int | None, str, int], tuple[subprocess.Popen, int]] = {}
_lock = threading.Lock()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _accepts(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def forward(ssh_target: str, ssh_port: int | None, ip: str, port: int) -> int:
    """A local port that reaches ip:port as seen from `ssh_target`. The key holds the guest ip,
    so a guest that came back with another address never reuses a stale forward."""
    key = (ssh_target, ssh_port, ip, port)
    with _lock:
        if key in _forwards:
            proc, local = _forwards[key]
            if proc.poll() is None and _accepts(local):
                return local
            _stop(proc)
            del _forwards[key]
        local = _free_port()
        cmd = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
               "-L", f"127.0.0.1:{local}:{ip}:{port}", *(["-p", str(ssh_port)] if ssh_port else []), ssh_target]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 10
        while not _accepts(local):
            if proc.poll() is not None:
                raise VmError(f"ssh forward to {ssh_target} failed: {(proc.stderr.read() or '').strip() or f'exit {proc.returncode}'}")
            if time.monotonic() > deadline:
                _stop(proc)
                raise VmError(f"ssh forward to {ssh_target} did not open within 10s")
            time.sleep(0.1)
        _forwards[key] = (proc, local)
        return local


@atexit.register
def _close_all() -> None:
    for proc, _ in _forwards.values():
        _stop(proc)


def ssh_run(ssh_target: str, ssh_port: int | None, argv: list[str], timeout: float = 20) -> str:
    cmd = ["ssh", "-o", "BatchMode=yes", *(["-p", str(ssh_port)] if ssh_port else []), ssh_target, "--", *argv]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        raise VmError(f"ssh {ssh_target} timed out") from e
    if r.returncode != 0:
        raise VmError(f"ssh {ssh_target} {' '.join(argv)} failed: {r.stderr.strip() or f'exit {r.returncode}'}")
    return r.stdout
