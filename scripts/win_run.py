"""Run a synced build command or clean old build directories in the Windows VM."""

import asyncio
import base64
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys

from guestpilot import ops, vms

BRIDGE_IP = "192.168.122.1"


def job_exit_code(reply: dict) -> int:
    """Extract a job's exit code; missing/None means it ended abnormally."""
    code = reply.get("exit_code")
    return 1 if code is None else code


@contextmanager
def vm_lock(host: str):
    """Hold ~/build/.vm.lock on `host` over an ssh pipe so one VM run executes at a time."""
    # Closing stdin (or dying) ends cat on the remote, releasing flock even when signals fail over ssh.
    lock = subprocess.Popen(
        ["ssh", host, "mkdir -p ~/build && exec 8>>~/build/.vm.lock && flock 8 && echo LOCKED && cat >/dev/null"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        print(f"waiting for the VM lock on {host}...", file=sys.stderr, flush=True)
        for line in lock.stdout:
            if "LOCKED" in line:
                break
        else:
            sys.exit("could not take ~/build/.vm.lock")
        yield
    finally:
        if lock.stdin:
            lock.stdin.close()
        lock.wait(timeout=30)


async def _ensure_vm_ready(name: str) -> str:
    vm = vms.find(name).id
    subprocess.run(["virsh", "start", name], capture_output=True)  # no-op error when already running
    r = await ops.vm_ready(vm, timeout=300)
    if not r["ready"]:
        sys.exit(f"VM not ready: {r.get('missing')}")
    return vm


async def _follow_job(vm: str, argv: list[str]) -> int:
    job = await ops.vm_job_start(vm, argv)
    off = 0
    while True:
        r = await ops.vm_job_log(vm, job["id"], offset=off, wait=30)
        if r["text"]:
            print(r["text"], end="", flush=True)
        off = r["next_offset"]
        if not r["running"]:
            if r.get("exit_code") is None:
                print("job ended without an exit code", file=sys.stderr)
            return job_exit_code(r)


async def _run_in_vm(host: str, name: str, slug: str, rdir: str, cmd: list[str]) -> int:
    vm = await _ensure_vm_ready(name)
    port = 8000 + os.getpid() % 1000
    token = secrets.token_urlsafe(16)
    scripts_dir = Path(__file__).resolve().parent
    q_slug = shlex.quote(slug)
    # Build .rv-files-all relative to ~/build/<slug> and include it in src.tar for guest stale-file cleanup.
    prep = (
        f"set -e; cd ~/build/{q_slug}; d=$(mktemp -d); "
        "{ for m in */.rv-files; do [ -f \"$m\" ] || continue; p=${m%.rv-files}; "
        "awk -v p=\"$p\" 'length($0) {print p $0}' \"$m\"; done; } | LC_ALL=C sort -u > .rv-files-all; "
        "{ cat .rv-files-all; printf '%s\\n' .rv-files-all; } | tar -cf \"$d/src.tar\" -T -; "
        "printf '%s\\n' \"$d\""
    )
    d = ""
    srv = None
    remote_pid = None
    try:
        d = subprocess.run(["ssh", host, prep], capture_output=True, text=True, check=True).stdout.strip().splitlines()[-1]
        srv = subprocess.Popen(
            ["ssh", host, "python3", "-", BRIDGE_IP, str(port), token, f"{d}/src.tar"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert srv.stdin is not None and srv.stdout is not None and srv.stderr is not None
        srv.stdin.write((scripts_dir / "serve_once.py").read_text())
        srv.stdin.close()
        for line in srv.stdout:
            if line.startswith("READY "):
                _, pid_s, port_s = line.split()
                remote_pid, port = int(pid_s), int(port_s)
                break
        else:
            err = srv.stderr.read().strip()
            sys.exit(f"could not start source server: {err or 'unknown error'}")

        gdir = "C:\\ProgramData\\deskbox-win\\"
        vms.transfer(vm, scripts_dir / "windows" / "run.ps1", gdir + "run.ps1", False)
        argv = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            gdir + "run.ps1",
            f"http://{BRIDGE_IP}:{port}/{token}",
            f"C:\\build\\{slug}",
            rdir,
            *cmd,
        ]
        return await _follow_job(vm, argv)
    finally:
        if srv is not None:
            if srv.poll() is None:
                srv.kill()
                if remote_pid is not None:
                    subprocess.run(["ssh", host, f"kill {remote_pid} 2>/dev/null || true"], capture_output=True)
            for stream in (srv.stdout, srv.stderr):
                if stream is not None:
                    stream.close()
            srv.wait(timeout=10)
        if d:
            subprocess.run(["ssh", host, f"rm -rf -- {shlex.quote(d)}"], capture_output=True)


async def _clean_in_vm(name: str, days: int) -> int:
    vm = await _ensure_vm_ready(name)
    ps = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$root = 'C:\\build'\n"
        "if (-not (Test-Path -LiteralPath $root -PathType Container)) { exit 0 }\n"
        "$rootFull = [System.IO.Path]::GetFullPath($root).TrimEnd('\\', '/') + '\\'\n"
        f"$cutoff = (Get-Date).AddDays(-{days})\n"
        "Get-ChildItem -LiteralPath $root -Directory | Where-Object { $_.LastWriteTime -lt $cutoff } | ForEach-Object {\n"
        "    $full = [System.IO.Path]::GetFullPath($_.FullName)\n"
        "    if ($full.StartsWith($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {\n"
        "        Remove-Item -LiteralPath $full -Recurse -Force\n"
        "        Write-Output $full\n"
        "    }\n"
        "}\n"
    )
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    return await _follow_job(vm, ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc])


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    host, name = os.environ["RV_HOST"], os.environ["RV_NAME"]
    if len(args) in (1, 2) and args[0] == "clean":
        raw_days = args[1] if len(args) == 2 else "14"
        try:
            days = int(raw_days)
        except ValueError:
            sys.exit(f"clean: invalid days: {raw_days}")
        if days < 0:
            sys.exit(f"clean: days must be >= 0: {days}")
        with vm_lock(host):
            return asyncio.run(_clean_in_vm(name, days))

    if len(args) < 2:
        sys.exit("usage: win_run.py <slug> <dir> -- <cmd...>")
    slug, rdir, *cmd = args
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd:
        sys.exit("run: no command")
    with vm_lock(host):
        return asyncio.run(_run_in_vm(host, name, slug, rdir, cmd))


if __name__ == "__main__":
    sys.exit(main())
