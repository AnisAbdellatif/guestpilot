"""UTM's AppleScript bridge: lifecycle, guest commands with captured output, snapshots, config.

`utmctl exec` discards the guest's output and exit code; the AppleScript `execute ... with
output capturing` + `get result` pair returns both, so everything here goes through osascript.
Arguments travel as argv, never interpolated into the script, so no quoting issues.
"""

import os
import selectors
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

STATE_DIR = Path(os.environ.get("UTM_MCP_STATE") or Path.home() / ".local/state/utm-mcp")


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
  set s to character id 31
  tell application "UTM"
    set p to execute vm at exe with arguments args with output capturing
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

_ADD_QEMU_ARG = _FIND + """
on run argv
  set vm to my findVM(item 1 of argv)
  set arg to item 2 of argv
  tell application "UTM"
    set conf to configuration of vm
    set qargs to qemu additional arguments of conf
    repeat with a in qargs
      if argument string of a is arg then return "present"
    end repeat
    set end of qargs to {argument string:arg}
    set qemu additional arguments of conf to qargs
    update configuration vm with conf
  end tell
  return "added"
end run
"""


class UtmError(RuntimeError):
    pass


@dataclass
class Vm:
    id: str
    name: str
    status: str
    backend: str


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool


def osa(script: str, *args: str, timeout: float = 120) -> str:
    """Runs an AppleScript with `args` as argv and returns its result text."""
    try:
        r = subprocess.run(
            ["osascript", "-", *args], input=script, capture_output=True, text=True, timeout=timeout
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
    if method not in ("request", "force", "kill"):
        raise UtmError("method must be request, force or kill")
    osa(_STOP, vm, method)


def ips(vm: str) -> list[str]:
    return [ip for ip in osa(_IP, vm).splitlines() if ip]


MAX_OUT = 1 << 20  # per stream: beyond this the guest's output is dropped and ssh is killed


def _capped(cmd: list[str], timeout: float) -> ExecResult:
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    bufs = {p.stdout.fileno(): bytearray(), p.stderr.fileno(): bytearray()}
    deadline, full = time.monotonic() + timeout, False
    with p, selectors.DefaultSelector() as sel:
        for fd in bufs:
            sel.register(fd, selectors.EVENT_READ)
        while sel.get_map() and not full:
            left = deadline - time.monotonic()
            if left <= 0:
                p.kill()
                p.wait()
                return ExecResult(None, "", "still running after the timeout (the ssh session was dropped)", True)
            for k, _ in sel.select(left):
                chunk = os.read(k.fd, 65536)
                if not chunk:
                    sel.unregister(k.fd)
                    continue
                b = bufs[k.fd]
                b += chunk[: MAX_OUT - len(b)]
                full = full or len(b) >= MAX_OUT
        if full:
            p.kill()
        code = p.wait()
    out, err = (bytes(b).decode(errors="replace") for b in bufs.values())
    if full:
        return ExecResult(None, out, err + "\n[output over 1 MiB per stream: truncated, ssh session dropped]", False)
    return ExecResult(code, out, err, False)


def _ssh(vm: str, argv: list[str], timeout: float) -> ExecResult:
    """Apple Virtualization guests have no guest agent: run over SSH as UTM_MCP_SSH_USER (key
    UTM_MCP_SSH_KEY, else the usual ones; never a password). The host key is not pinned
    (shortcut: a local VM whose address gets reused; pin it if the network isn't yours)."""
    user = os.environ.get("UTM_MCP_SSH_USER")
    if not user:
        raise UtmError("Apple-backend VMs have no guest agent: enable Remote Login in the guest, authorize a key and set UTM_MCP_SSH_USER (and UTM_MCP_SSH_KEY)")
    ip = next((i for i in ips(vm) if "." in i), None)
    if ip is None:
        raise UtmError("the guest reports no IPv4 address")
    key = os.environ.get("UTM_MCP_SSH_KEY")
    cmd = ["ssh", "-a", "-x", "-o", "ClearAllForwardings=yes",
           "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           "-o", "LogLevel=ERROR", "-o", f"ConnectTimeout={min(int(timeout), 15)}",
           *(["-i", key, "-o", "IdentitiesOnly=yes"] if key else []), f"{user}@{ip}", shlex.join(argv)]
    return _capped(cmd, timeout)


def execute(vm: str, argv: list[str], timeout: float = 60) -> ExecResult:
    """Runs argv[0] with argv[1:] in the guest (as the guest agent's user) and waits for it."""
    if not argv:
        raise UtmError("argv must name an executable")
    if find(vm).backend == "apple":
        return _ssh(vm, argv, timeout)
    return parse_exec(osa(_EXEC, vm, str(timeout), *argv, timeout=timeout + 60))


def parse_exec(out: str) -> ExecResult:
    state, rest = out.split(SEP, 1)
    if state == "running":
        return ExecResult(None, "", f"still running after the timeout (guest pid {rest})", True)
    code, stdout, stderr = rest.split(SEP, 2)
    return ExecResult(int(code), stdout, stderr, False)


def snapshots(vm: str, action: str, name: str = "") -> str:
    if action not in ("list", "create", "restore", "delete"):
        raise UtmError("action must be list, create, restore or delete")
    if action != "list" and not name:
        raise UtmError(f"{action} needs a snapshot name")
    return osa(_SNAPSHOTS, vm, action, name, timeout=600)


def add_qemu_arg(vm: str, arg: str) -> bool:
    """Appends an extra QEMU argument to a stopped VM's config; False if it was already there."""
    return osa(_ADD_QEMU_ARG, vm, arg) == "added"
