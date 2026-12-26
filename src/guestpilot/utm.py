"""UTM's AppleScript bridge: lifecycle, guest commands with captured output, snapshots, config.

`utmctl exec` discards the guest's output and exit code; the AppleScript `execute ... with
output capturing` + `get result` pair returns both, so everything here goes through osascript.
Arguments travel as argv, never interpolated into the script, so no quoting issues.
"""

import contextlib
import ipaddress
import os
import shlex
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .vms import env, ExecResult, Vm, VmError, check_snapshot, check_stop  # noqa: F401  (re-exported: callers and tests still say utm.Vm)

STATE_DIR = Path(env("STATE") or Path.home() / ".local/state/guestpilot")


def state_dir() -> Path:
    """Host-side state (helper cert pins, ssh known_hosts, signing keychain), private to the user."""
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return STATE_DIR

SEP = "\x1f"  # ASCII unit separator: never appears in VM names or command output in practice

# Every script receives the VM name or UUID as item 1 of argv and resolves it the same way.
_FIND = """
on findVM(vmRef)
  tell application "UTM"
    repeat with vm in virtual machines
      if (name of vm is vmRef) or (id of vm is vmRef) then return contents of vm
    end repeat
  end tell
  error "no UTM virtual machine named or with id " & quote & vmRef & quote
end findVM
"""

_LIST = """
on run argv
  set s to character id 31
  set out to ""
  tell application "UTM"
    repeat with vm in virtual machines
      set out to out & (id of vm) & s & (name of vm) & s & (status of vm as text) & s & (backend of vm as text) & linefeed
    end repeat
  end tell
  return out
end run
"""

_RUNNING = 'application id "com.utmapp.UTM" is running'  # by id, outside a tell block: does not open UTM

_START = _FIND + """
on run argv
  tell application "UTM" to start (my findVM(item 1 of argv))
end run
"""

_STOP = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  set how to item 2 of argv
  tell application "UTM"
    if how is "force" then
      stop vm by force
    else if how is "kill" then
      stop vm by kill
    else
      stop vm by request
    end if
  end tell
end run
"""

_IP = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  tell application "UTM" to set ips to query ip vm
  set AppleScript's text item delimiters to linefeed
  return ips as text
end run
"""

_EXEC = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  set waitSecs to (item 2 of argv) as real
  set exe to item 3 of argv
  set args to {}
  if (count of argv) > 3 then set args to items 4 thru -1 of argv
  set hasInput to (system attribute "GUESTPILOT_HAS_INPUT") is "1"
  set stdinText to ""
  if hasInput then set stdinText to system attribute "GUESTPILOT_INPUT"
  set s to character id 31
  tell application "UTM"
    if hasInput then
      set p to execute vm at exe with arguments args using input stdinText with output capturing
    else
      set p to execute vm at exe with arguments args with output capturing
    end if
    set waited to 0
    repeat
      set r to get result p
      if exited of r then exit repeat
      if waited >= waitSecs then return "running" & s & (id of p)
      delay 0.25
      set waited to waited + 0.25
    end repeat
    set o to ""
    set e to ""
    try
      set o to output text of r
    end try
    try
      set e to error text of r
    end try
    return "exited" & s & (exit code of r) & s & o & s & e
  end tell
end run
"""

_SNAPSHOTS = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  set action to item 2 of argv
  tell application "UTM"
    if action is "list" then
      set out to ""
      repeat with sn in snapshots of vm
        set out to out & (name of sn) & linefeed
      end repeat
      return out
    else if action is "create" then
      return name of (create snapshot vm named (item 3 of argv))
    else if action is "restore" then
      restore (first snapshot of vm whose name is (item 3 of argv))
    else if action is "delete" then
      delete snapshot (first snapshot of vm whose name is (item 3 of argv))
    end if
  end tell
  return ""
end run
"""

_SET_QMP_ARG = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  set arg to item 2 of argv
  tell application "UTM"
    set conf to configuration of vm
    set qargs to qemu additional arguments of conf
    set kept to {}
    set found to false
    set removed to false
    considering case
      repeat with a in qargs
        set s to argument string of a
        if s is arg then
          set found to true
          set end of kept to contents of a
        else if s starts with "-qmp " then
          set removed to true
        else
          set end of kept to contents of a
        end if
      end repeat
    end considering
    if found and not removed then return "present"
    if not found then set end of kept to {argument string:arg}
    set qemu additional arguments of conf to kept
    update configuration vm with conf
  end tell
  if removed then return "replaced"
  return "added"
end run
"""


UtmError = VmError  # the old name, still raised and caught across the tree


def osa(script: str, *args: str, timeout: float = 120, env: dict | None = None) -> str:
    """Runs an AppleScript with `args` as argv and returns its result text."""
    run_env = {**os.environ, **env} if env is not None else None
    try:
        r = subprocess.run(
            ["osascript", "-", *args], input=script, capture_output=True, text=True, timeout=timeout, env=run_env
        )
    except subprocess.TimeoutExpired as e:
        raise UtmError(f"osascript timed out after {timeout:.0f}s") from e
    if r.returncode != 0:
        raise UtmError(r.stderr.strip() or f"osascript exited {r.returncode}")
    return r.stdout.removesuffix("\n")


def list_vms() -> list[Vm]:
    return [Vm(*line.split(SEP)) for line in osa(_LIST).splitlines() if line]


def find(vm: str) -> Vm:
    for v in list_vms():
        if vm in (v.name, v.id):
            return v
    raise UtmError(f"no UTM virtual machine named or with id {vm!r}")


def start(vm: str) -> None:
    osa(_START, vm)


def stop(vm: str, method: str = "request") -> None:
    check_stop(method)
    osa(_STOP, vm, method)


def ips(vm: str) -> list[str]:
    return [ip for ip in osa(_IP, vm).splitlines() if ip]


MAX_OUT = 1 << 20  # per stream: beyond this the guest's output is dropped and ssh is killed


def _capped(cmd: list[str], timeout: float, input: bytes | None = None) -> ExecResult:
    """Runs cmd with each output stream capped at MAX_OUT and a total deadline. Pump threads, not selectors: Windows
    selectors cannot wait on pipes."""
    stdin = subprocess.PIPE if input is not None else subprocess.DEVNULL
    p = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    bufs, full = (bytearray(), bytearray()), threading.Event()

    def pump(stream, buf):
        while chunk := os.read(stream.fileno(), 65536):
            buf += chunk[: MAX_OUT - len(buf)]
            if len(buf) >= MAX_OUT:
                full.set()
                return

    readers = [threading.Thread(target=pump, args=(s, b), daemon=True) for s, b in ((p.stdout, bufs[0]), (p.stderr, bufs[1]))]
    with p:
        for t in readers:
            t.start()
        if input is not None:
            assert p.stdin is not None
            try:
                p.stdin.write(input)
            except (BrokenPipeError, OSError):  # the child exited without reading (EPIPE; Windows reports EINVAL)
                pass
            finally:
                with contextlib.suppress(BrokenPipeError, OSError):
                    p.stdin.close()
        deadline = time.monotonic() + timeout
        while any(t.is_alive() for t in readers) and not full.is_set():
            if time.monotonic() >= deadline:
                p.kill()
                p.wait()
                return ExecResult(None, "", "still running after the timeout (the ssh session was dropped)", True)
            for t in readers:
                t.join(0.02)
        if full.is_set():
            p.kill()
        code = p.wait()
        for t in readers:
            t.join(1)
    out, err = (bytes(b).decode(errors="replace") for b in bufs)
    if full.is_set():
        return ExecResult(None, out, err + "\n[output over 1 MiB per stream: truncated, ssh session dropped]", False)
    return ExecResult(code, out, err, False)


def _usable_ipv4(ip: str) -> bool:
    """True when `ip` is a valid, routable IPv4 address (not loopback, link-local, multicast, or unspecified)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and not (
        addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified
    )


def _ssh_command(vm_id: str, argv: list[str], timeout: float) -> list[str]:
    """Apple Virtualization guests have no guest agent: run over SSH as GUESTPILOT_SSH_USER (key
    GUESTPILOT_SSH_KEY, else the usual ones; never a password). Host keys are pinned per VM in
    state_dir()/known_hosts (trust on first use via HostKeyAlias)."""
    user = env("SSH_USER")
    if not user:
        raise UtmError("Apple-backend VMs have no guest agent: enable Remote Login in the guest, authorize a key and set GUESTPILOT_SSH_USER (and GUESTPILOT_SSH_KEY)")
    ip = next((i for i in ips(vm_id) if _usable_ipv4(i)), None)
    if ip is None:
        raise UtmError("the guest reports no IPv4 address")
    known_hosts = state_dir() / "known_hosts"
    key = env("SSH_KEY")
    return ["ssh", "-a", "-x", "-o", "ClearAllForwardings=yes",
           "-o", "BatchMode=yes",
           "-o", f"HostKeyAlias=utm-{vm_id}",
           "-o", f"UserKnownHostsFile={known_hosts}",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", "LogLevel=ERROR", "-o", f"ConnectTimeout={min(int(timeout), 15)}",
           *(["-i", key, "-o", "IdentitiesOnly=yes"] if key else []), "--", f"{user}@{ip}", shlex.join(argv)]


def _check_ssh_key(vm_id: str, code: int | None, stderr: str) -> None:
    if code == 255 and (
        "Host key verification failed" in stderr or "REMOTE HOST IDENTIFICATION HAS CHANGED" in stderr
    ):
        raise UtmError(
            f"the SSH host key of VM {vm_id} changed. If the guest was reinstalled, run: "
            f"ssh-keygen -R utm-{vm_id} -f '{state_dir() / 'known_hosts'}'"
        )


def _ssh(vm_id: str, argv: list[str], timeout: float, input: str | None = None) -> ExecResult:
    cmd = _ssh_command(vm_id, argv, timeout)
    r = _capped(cmd, timeout) if input is None else _capped(cmd, timeout, input.encode())
    _check_ssh_key(vm_id, r.exit_code, r.stderr)
    return r


# shortcut: a disconnected guest may retain its temp, add remote scavenging if orphan cleanup is needed.
_SSH_PUSH = r'''p=$1
case $p in /*|./*|../*) ;; *) p=./$p;; esac
umask 077
t=$(mktemp "$p.guestpilot.XXXXXX") || exit 1
trap 'rm -f -- "$t"' 0
trap 'exit 1' HUP INT TERM
cat > "$t" && [ "$(wc -c < "$t")" -eq "$2" ] && mv -f -- "$t" "$p"
'''


def _ssh_transfer(vm_id: str, local: Path, guest_path: str, upload: bool) -> int:
    timeout = 3600

    def run(argv, stdin, stdout):
        cmd = _ssh_command(vm_id, argv, timeout)
        with tempfile.TemporaryFile() as err:
            try:
                r = subprocess.run(cmd, stdin=stdin, stdout=stdout, stderr=err, timeout=timeout)
            except subprocess.TimeoutExpired as e:
                raise UtmError(f"SSH transfer timed out after {timeout}s") from e
            err.seek(0)
            detail = err.read(8192).decode(errors="replace").strip()
        _check_ssh_key(vm_id, r.returncode, detail)
        if r.returncode != 0:
            raise UtmError(f"SSH transfer failed (exit {r.returncode}): {detail}")

    if not upload:
        with local.open("rb") as src:
            size = os.fstat(src.fileno()).st_size
            run(["sh", "-c", _SSH_PUSH, "sh", guest_path, str(size)], src, subprocess.DEVNULL)
        return size

    part = tempfile.NamedTemporaryFile(dir=local.parent, prefix=f".{local.name}.", suffix=".part", delete=False)
    try:
        with part:
            run(["sh", "-c", 'cat < "$1"', "sh", guest_path], subprocess.DEVNULL, part)
            size = os.fstat(part.fileno()).st_size
        os.replace(part.name, local)
        return size
    finally:
        Path(part.name).unlink(missing_ok=True)


def execute(vm: str, argv: list[str], timeout: float = 60, input: str | None = None) -> ExecResult:
    """Runs argv[0] with argv[1:] in the guest (as the guest agent's user) and waits for it."""
    if not argv:
        raise UtmError("argv must name an executable")
    return _exec(find(vm), argv, timeout, input)


def _exec(vm: Vm, argv: list[str], timeout: float, input: str | None = None) -> ExecResult:
    if vm.backend == "apple":
        return _ssh(vm.id, argv, timeout, input)
    env = {"GUESTPILOT_HAS_INPUT": "1", "GUESTPILOT_INPUT": input} if input is not None else None
    return parse_exec(osa(_EXEC, vm.id, str(timeout), *argv, timeout=timeout + 60, env=env))


def parse_exec(out: str) -> ExecResult:
    state, rest = out.split(SEP, 1)
    if state == "running":
        return ExecResult(None, "", f"still running after the timeout (guest pid {rest})", True)
    code, stdout, stderr = rest.split(SEP, 2)
    return ExecResult(int(code), stdout, stderr, False)


def snapshots(vm: str, action: str, name: str = "") -> str:
    check_snapshot(action, name)
    return osa(_SNAPSHOTS, vm, action, name, timeout=600)


def set_qmp_arg(vm: str, arg: str) -> str:
    """Sets a VM's -qmp argument, dropping older -qmp entries; returns 'added', 'replaced' or 'present'."""
    return osa(_SET_QMP_ARG, vm, arg)


class UtmBackend:
    label = "utm"
    qmp_needs_setup = True

    def closed(self) -> bool:
        try:
            return osa(_RUNNING, timeout=10) != "true"
        except UtmError:
            return True  # unknown: do not risk opening it unasked

    def list_vms(self) -> list[Vm]:
        return list_vms()

    def start(self, vm: Vm) -> None:
        start(vm.id)

    def stop(self, vm: Vm, method: str) -> None:
        stop(vm.id, method)

    def ips(self, vm: Vm) -> list[str]:
        return ips(vm.id)

    def execute(self, vm: Vm, argv: list[str], timeout: float, input: str | None = None) -> ExecResult:
        return _exec(vm, argv, timeout, input)

    def snapshots(self, vm: Vm, action: str, name: str) -> str:
        return snapshots(vm.id, action, name)

    def qmp(self, vm: Vm, commands: list[tuple[str, dict]]) -> object:
        from . import qmp

        return qmp._socket_run(vm.id, commands)

    def screenshot_ppm(self, vm: Vm) -> bytes:
        from . import qmp

        return qmp._screendump_ppm(vm.id)

    def transfer(self, vm: Vm, local: Path, guest_path: str, upload: bool) -> int:
        if vm.backend == "apple":
            return _ssh_transfer(vm.id, local, guest_path, upload)
        from . import transfer

        return transfer.transfer(vm.id, local, guest_path, upload)

    def endpoint(self, vm: Vm, ip: str, port: int) -> tuple[str, int]:
        return ip, port

    def peer_ip(self, vm: Vm, ip: str) -> str:
        from . import transfer

        return transfer.host_ip_facing(ip)
