"""MCP tools for operating a guest: jobs, readiness, processes, event logs, log tails, closing windows.

Jobs, processes and closing need the in-guest helper (Windows or Linux, vm_helper_install); vm_ready,
vm_events and vm_tail need only the guest agent. Plain async functions; server.py registers them.
"""

import asyncio
import base64
import re
import time
import urllib.parse

from . import guest, vms
from .desktop import _call, _compact

_now = time.monotonic
MAX_TAIL_BYTES = 256 * 1024
_LEVELS = {"critical": 1, "error": 2, "warning": 3, "info": 4}
_NAME = re.compile(r"[\w .\-/]+")
# PowerShell ends a single-quoted string at any of these, not only at the ASCII quote
_QUOTES = "'‘’‚‛"


def _ps_str(s: str) -> str:
    """`s` as a PowerShell single-quoted literal: every quote character doubled, nothing else is special."""
    if "\x00" in s:
        raise vms.VmError("a value contains a NUL character")
    return "'" + "".join(c * 2 if c in _QUOTES else c for c in s) + "'"


def _name(what: str, value: str) -> str:
    if not _NAME.fullmatch(value):
        raise vms.VmError(f"{what} may only contain letters, digits, spaces and _ . - /")
    return value


def _int(what: str, value: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise vms.VmError(f"{what} must be an integer from {low} to {high}")
    return value


async def _ps(vm: str, script: str, timeout: float = 60) -> str:
    """Runs a PowerShell script as SYSTEM through the guest agent; -EncodedCommand keeps every value out of the command line."""
    enc = base64.b64encode(("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + script).encode("utf-16-le")).decode()
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc]
    r = await asyncio.to_thread(vms.execute, vm, argv, timeout)
    if r.exit_code != 0:
        raise vms.VmError(f"guest powershell failed (exit {r.exit_code}): {(r.stderr or r.stdout).strip()[:500]}")
    return r.stdout.strip()


async def vm_job_start(vm: str, argv: list[str], as_: str = "user", cwd: str | None = None, show: bool = False) -> dict:
    """Starts a long-running program in the guest that outlives this call (a build, an installer, a
    server) and returns {id, pid}. Output (stdout and stderr, interleaved) is kept in a log you read
    with vm_job_log. Use jobs, not vm_exec with a long timeout, for anything that takes more than
    a minute. argv[0] is the executable, no shell: ["cmd.exe", "/c", "..."] or ["/bin/sh", "-c", "..."] for shell
    syntax. as_: user (default), admin or system, as for vm_run_user. Needs the helper (Windows, Linux)."""
    body = {"argv": argv, "as": as_, "show": show, "cwd": cwd}
    return await _call(vm, "POST", "/job/start", {k: v for k, v in body.items() if v is not None})


async def vm_job_log(vm: str, id: str, offset: int = 0, wait: int = 0, max_bytes: int = 65536) -> dict:
    """Reads a job's output from byte `offset`: {id, pid, running, exit_code (once it ended), size,
    offset, next_offset, text, truncated}. To follow a job, pass next_offset back as offset each
    time; with wait=N seconds the call returns as soon as there is new text or the job ends, else
    after N seconds (polls every second). Use it for builds and installs instead of long vm_exec
    timeouts. truncated: the log hit its 64 MB cap and stops growing."""
    path = "/job?" + urllib.parse.urlencode({"id": id, "offset": offset, "max_bytes": max_bytes})
    deadline = _now() + wait
    while True:
        r = await _call(vm, "GET", path)
        if r["text"] or not r["running"] or _now() >= deadline:
            return r
        await asyncio.sleep(1)


async def vm_job_stop(vm: str, id: str) -> dict:
    """Kills a job and its child processes. Returns {ok, id, running, exit_code}; a killed job's exit_code is -1."""
    return await _call(vm, "POST", "/job/stop", {"id": id})


async def vm_jobs(vm: str) -> str:
    """Lists jobs, newest first, as compact JSON: id, pid, running, exit_code, size (log bytes), argv0.
    Jobs and their logs are deleted after 7 days."""
    return _compact(await _call(vm, "GET", "/jobs"))


async def vm_ready(vm: str, timeout: int = 180, need_helper: bool = True) -> dict:
    """Waits until the VM can be driven: the guest agent answers and, with need_helper, the helper
    reports a logged-in user and an active session; on Windows also the Default desktop (not on the
    lock screen or a UAC prompt). Use it after vm_start, a reboot or a QMP change. Returns
    {ready, agent, helper, user, session, desktop, waited_s}; on timeout ready is false and
    `missing` says what never came up (no exception). Linux guests where the helper isn't
    installed: only the agent counts."""
    start, windows = _now(), None
    out = {"ready": False, "agent": False, "helper": False, "user": None, "session": None, "desktop": None}
    while True:
        bare = False  # Linux guest without the helper installed: the agent alone counts
        try:
            out["agent"] = bool(await asyncio.to_thread(vms.ips, vm))
        except vms.VmError:
            out["agent"] = False
        if out["agent"] and need_helper:
            if windows is None:
                windows = await asyncio.to_thread(guest.is_windows, vm)
            try:
                info = await _call(vm, "GET", "/info", timeout=3)
                out.update(helper=True, user=info.get("user") or None, session=info.get("session"), desktop=info.get("desktop"))
            except vms.VmError as e:
                out["helper"] = False
                bare = not windows and "not installed" in str(e)
        needs = need_helper and not bare
        out["ready"] = out["agent"] and (not needs or (out["helper"] and bool(out["user"]) and out["session"] == "active" and (not windows or out["desktop"] == "Default")))
        if out["ready"] or _now() - start >= timeout:
            break
        await asyncio.sleep(3)
    out["waited_s"] = round(_now() - start, 1)
    if not out["ready"]:
        out["missing"] = _missing(out, need_helper, bool(windows))
    return out


async def vm_reboot(vm: str, timeout: int = 300) -> dict:
    """Reboots the guest as a clean shutdown followed by a fresh start from the host, then waits
    like vm_ready. Use it instead of `reboot` / `shutdown /r` inside the guest: UTM's QEMU often
    hangs on a guest-initiated warm reset (black screen, no agent; utmapp/UTM#3344). If the guest
    hasn't powered off after 120 s it is forced off (unsaved work is lost)."""
    if await asyncio.to_thread(guest.is_mac, vm):  # no guest agent: ask UTM for a clean shutdown
        windows = False
        await asyncio.to_thread(vms.stop, vm, "request")
    else:
        windows = await asyncio.to_thread(guest.is_windows, vm)
        argv = ["shutdown.exe", "/s", "/t", "0"] if windows else ["/bin/sh", "-c", "(sleep 1; systemctl poweroff) >/dev/null 2>&1 &"]
        try:
            await asyncio.to_thread(vms.execute, vm, argv, 15)
        except vms.VmError:
            pass  # the guest can go down before the agent answers; the status loop below decides
    start, forced = _now(), False
    while (found := await asyncio.to_thread(vms.find, vm)).status != "stopped":
        if not forced and _now() - start > 120:
            await asyncio.to_thread(vms.stop, vm, "force")
            forced = True
        await asyncio.sleep(2)
    guest.forget(found.id)
    await asyncio.to_thread(vms.start, vm)
    return {**await vm_ready(vm, timeout=timeout), "forced_off": forced}


def _missing(s: dict, needs_helper: bool, windows: bool = True) -> list[str]:
    if not s["agent"]:
        return ["guest agent"]
    if not needs_helper:
        return []
    if not s["helper"]:
        return ["helper"]
    checks = (("user", bool(s["user"])), ("session", s["session"] == "active"), ("desktop", s["desktop"] == "Default"))
    return [f"{k} (is {s[k]!r})" for k, ok in checks[: 3 if windows else 2] if not ok]


async def vm_ps(vm: str, name: str | None = None, user: str | None = None, sample_ms: int = 0) -> str:
    """Lists guest processes, biggest memory first, as compact JSON: pid, ppid, name, cmdline,
    session, user, cpu_s (CPU seconds so far), memory_mb, started (unix seconds); unreadable fields
    are left out. name / user: case-insensitive substrings. sample_ms (0-5000) measures twice
    that far apart and adds cpu_percent (share of all CPUs). Needs the helper (Windows, Linux)."""
    query = {k: v for k, v in (("name", name), ("user", user), ("sample_ms", sample_ms or None)) if v is not None}
    return _compact(await _call(vm, "GET", "/ps" + ("?" + urllib.parse.urlencode(query) if query else ""), timeout=sample_ms / 1000 + 60))


async def vm_kill(vm: str, pid: int, tree: bool = False) -> dict:
    """Kills a guest process (tree=True: its children too, children first). 404 if it is gone; the
    helper refuses pid 0 and 4, itself and its supervisor. Needs the helper (Windows, Linux)."""
    return await _call(vm, "POST", "/ps/kill", {"pid": pid, "tree": tree})


def _events_script(log: str, provider: str | None, level: str | None, since_minutes: int, contains: str | None, max: int) -> str:
    _name("log", log)
    if provider is not None:
        _name("provider", provider)
    if level is not None and level not in _LEVELS:
        raise vms.VmError(f"level must be one of {', '.join(_LEVELS)}")
    minutes, count = _int("since_minutes", since_minutes, 1, 525_600), _int("max", max, 1, 1000)
    lines = ["$ErrorActionPreference = 'Stop'", f"$f = @{{ LogName = {_ps_str(log)}; StartTime = (Get-Date).AddMinutes(-{minutes}) }}"]
    if provider is not None:
        lines.append(f"$f.ProviderName = {_ps_str(provider)}")
    if level is not None:
        lines.append(f"$f.Level = {_LEVELS[level]}")
    # with a text filter the cap must apply after it, so read more events first
    lines += [
        f"$n = {5000 if contains else count}",
        "try { $e = @(Get-WinEvent -FilterHashtable $f -MaxEvents $n) } catch { if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { $e = @() } else { throw } }",
    ]
    if contains:
        lines += [f"$c = {_ps_str(contains)}", "$e = @($e | Where-Object { $_.Message -and $_.Message.IndexOf($c, [StringComparison]::OrdinalIgnoreCase) -ge 0 })"]
    lines += [
        f"$r = @($e | Select-Object -First {count} | ForEach-Object {{ $m = [string]$_.Message; if ($m.Length -gt 500) {{ $m = $m.Substring(0, 500) }}",
        "  [pscustomobject]@{ time = $_.TimeCreated.ToUniversalTime().ToString('o'); level = $_.LevelDisplayName; provider = $_.ProviderName; id = $_.Id; message = $m } })",
        "if ($r.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject $r -Compress }",
    ]
    return "\n".join(lines)


async def vm_events(
    vm: str,
    log: str = "System",
    provider: str | None = None,
    level: str | None = None,
    since_minutes: int = 60,
    contains: str | None = None,
    max: int = 50,
) -> str:
    """Reads a Windows event log (newest first) as compact JSON [{time (UTC), level, provider, id,
    message (first 500 chars)}]; [] when nothing matches. log: System, Application, Security or a
    channel such as Microsoft-Windows-Kernel-Power/Thermal-Operational. level: critical, error,
    warning or info (that level only). provider filters by event source; contains is a
    case-insensitive text match on the message. Runs through the guest agent, no helper needed."""
    script = _events_script(log, provider, level, since_minutes, contains, max)
    if not await asyncio.to_thread(guest.is_windows, vm):
        raise vms.VmError("vm_events reads Windows event logs; this guest is not Windows")
    return await _ps(vm, script, 120)


async def vm_tail(vm: str, path: str, lines: int = 100) -> str:
    """The last `lines` lines of a guest text file (a job log, a service log, /var/log/syslog), at
    most 256 KB. Windows reads it as UTF-8. Runs through the guest agent, no helper needed."""
    n = _int("lines", lines, 1, 100_000)
    if await asyncio.to_thread(guest.is_mac, vm):
        # Apple-backend guests run over _ssh's 1 MiB cap; bound bytes in-guest within MAX_TAIL_BYTES.
        script = 'set -o pipefail; tail -c "$3" -- "$2" | tail -n "$1"'  # macOS /bin/sh is bash: pipefail keeps a missing file an error
        argv = ["/bin/sh", "-c", script, "sh", str(n), path, str(MAX_TAIL_BYTES)]
    elif await asyncio.to_thread(guest.is_windows, vm):
        out = await _ps(vm, f"Get-Content -LiteralPath {_ps_str(path)} -Tail {n} -Encoding UTF8", 60)
        return out[-MAX_TAIL_BYTES:]
    else:
        argv = ["tail", "-n", str(n), "--", path]
    r = await asyncio.to_thread(vms.execute, vm, argv, 60)
    if r.exit_code != 0:
        raise vms.VmError(f"tail failed (exit {r.exit_code}): {r.stderr.strip()[:300]}")
    return r.stdout[-MAX_TAIL_BYTES:]


async def vm_close(
    vm: str,
    hwnd: int | None = None,
    pid: int | None = None,
    process: str | None = None,
    discard: bool = True,
    timeout: int = 5,
    kill: bool = True,
) -> dict:
    """Closes windows the polite way and handles their "save changes?" prompts, instead of
    vm_window close plus finding and clicking the prompt yourself. Give exactly one of hwnd, pid or
    process (e.g. "notepad.exe"). Sends a close request, then for up to `timeout` seconds answers
    verified in-target save prompts: discard=True clicks "Don't save"; discard=False reports them
    and leaves them open. External dialogs cannot be ownership-verified by the current helper and
    are left open, even with kill=True. Pre-existing non-target windows are never searched.
    After the timeout, kill=True may end remaining target processes; hwnd selection never kills
    a process with non-target windows. pid/process selection is explicitly process-wide.
    Returns {closed: [hwnd], dialogs: [{hwnd, title, clicked}], killed: [pid], left: [hwnd]}.
    Killing skips app cleanup, e.g. Notepad restores killed tabs. Needs the helper."""
    body = {"hwnd": hwnd, "pid": pid, "process": process, "discard": discard, "timeout_ms": timeout * 1000, "kill": kill}
    return await _call(vm, "POST", "/close", {k: v for k, v in body.items() if v is not None}, timeout + 30)


TOOLS = [vm_job_start, vm_job_log, vm_job_stop, vm_jobs, vm_ready, vm_reboot, vm_ps, vm_kill, vm_events, vm_tail, vm_close]
