"""libvirt hosts (local or over ssh) through `virsh`, with the QEMU guest agent for guest work.

Everything funnels through `_virsh`, so a test replaces that one method. The domain is always
addressed by UUID: names may hold spaces or clash across hosts.
"""

import base64
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import tunnel
from .vms import ExecResult, Vm, VmError, check_snapshot, check_stop

CHUNK = 48 * 1024  # raw bytes per guest-file-write/read: 64 KiB of base64
BATCH = 64  # file commands per virsh process
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_STATES = {"running": "started", "shut off": "stopped", "paused": "paused"}
_STOP = {"request": ["shutdown"], "force": ["destroy", "--graceful"], "kill": ["destroy"]}


def _agent_json(cmd: str, **arguments) -> str:
    return json.dumps({"execute": cmd, "arguments": arguments})


def _agent_line(vm: Vm, cmd: str, **arguments) -> str:
    # single quotes: virsh's own line parser, since this goes on stdin rather than argv
    return f"qemu-agent-command {vm.id} '{_agent_json(cmd, **arguments)}'"


def _reply(raw: str) -> object:
    msg = json.loads(raw)
    if "error" in msg:
        raise VmError(f"{msg['error'].get('class')}: {msg['error'].get('desc')}")
    return msg.get("return")


def _dominfo(text: str) -> dict[str, str]:
    return {k.strip(): v.strip() for k, v in (l.split(":", 1) for l in text.splitlines() if ":" in l)}


class LibvirtBackend:
    qmp_needs_setup = False

    def __init__(self, uri: str):
        self.uri = uri
        u = urlsplit(uri)
        self.label = u.hostname or "local"
        self._remote = bool(u.hostname)
        self._ssh = "ssh" in u.scheme.split("+")
        self._target = f"{u.username}@{u.hostname}" if u.username else u.hostname
        self._ssh_port = u.port

    def _virsh(self, *args: str, input: str | None = None, timeout: float = 60) -> str:
        try:
            r = subprocess.run(["virsh", "-q", "-c", self.uri, *args], input=input, capture_output=True, text=True,
                               timeout=timeout, **({} if input is not None else {"stdin": subprocess.DEVNULL}))
        except FileNotFoundError:
            raise VmError("virsh not found: install libvirt's client tools") from None
        except subprocess.TimeoutExpired:
            raise VmError(f"virsh {args[0] if args else 'batch'} timed out after {timeout:.0f}s") from None
        if r.returncode != 0:
            raise VmError(r.stderr.strip() or r.stdout.strip() or f"virsh exited {r.returncode}")
        return r.stdout

    def _agent(self, vm: Vm, cmd: str, timeout: float = 60, **arguments) -> object:
        return _reply(self._virsh("qemu-agent-command", vm.id, _agent_json(cmd, **arguments), timeout=timeout))

    def _batch(self, lines: list[str]) -> list[object]:
        """Several agent commands in one virsh process (stdin), one reply line each, in order."""
        # virsh reading stdin echoes "virsh # <command>" per line (even without a tty); replies are the lines starting with '{'
        out = [x for x in self._virsh(input="\n".join(lines) + "\n", timeout=600).splitlines() if x.startswith("{")]
        if len(out) != len(lines):
            raise VmError(f"the guest agent answered {len(out)} of {len(lines)} commands")
        return [_reply(x) for x in out]

    def closed(self) -> bool:
        return False

    def list_vms(self) -> list[Vm]:
        names = [n for n in self._virsh("list", "--all", "--name").splitlines() if n.strip()]
        # Names with quotes or control characters cannot go through virsh's stdin parser: ask for those one by one (argv).
        odd = {n for n in names if any(c in ("'", '"') or ord(c) < 32 or ord(c) == 127 for c in n)}
        batch = [n for n in names if n not in odd]
        infos: dict[str, dict[str, str]] = {n: _dominfo(self._virsh("dominfo", n)) for n in odd}
        if batch:
            blocks: list[dict[str, str]] = []
            # split on \n so echoed "virsh # \r<dominfo ...>" stays one prompt line instead of splitting at \r
            for raw_line in self._virsh(input="\n".join(f"dominfo '{n}'" for n in batch) + "\n").split("\n"):
                line = raw_line.rstrip("\r")
                if line.startswith("virsh #") or ":" not in line:
                    continue
                if line.split(":", 1)[0].strip() == "Name":
                    blocks.append({})
                if blocks:
                    k, v = line.split(":", 1)
                    blocks[-1][k.strip()] = v.strip()
            if len(blocks) != len(batch):
                raise VmError(f"virsh dominfo answered {len(blocks)} of {len(batch)} domains")
            infos.update(zip(batch, blocks))
        vms = []
        for name in names:
            info = infos[name]
            if "UUID" not in info:
                raise VmError(f"virsh dominfo did not return a UUID for {name!r}")
            state = info.get("State", "")
            vms.append(Vm(info["UUID"], name, _STATES.get(state, state), "libvirt", self.label))
        return vms

    def start(self, vm: Vm) -> None:
        self._virsh("resume" if vm.status == "paused" else "start", vm.id)

    def stop(self, vm: Vm, method: str) -> None:
        check_stop(method)
        cmd, *flags = _STOP[method]
        self._virsh(cmd, vm.id, *flags)

    def ips(self, vm: Vm) -> list[str]:
        found = []
        for line in self._virsh("domifaddr", vm.id, "--source", "agent").splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] in ("ipv4", "ipv6"):
                ip = parts[3].split("/")[0]
                if not ip.startswith("127.") and ip != "::1" and not ip.lower().startswith("fe80:"):
                    found.append(ip)
        return found

    def execute(self, vm: Vm, argv: list[str], timeout: float, input: str | None = None) -> ExecResult:
        extra = {"input-data": base64.b64encode(input.encode()).decode()} if input is not None else {}
        pid = self._agent(vm, "guest-exec", path=argv[0], arg=argv[1:], **{"capture-output": True}, **extra)["pid"]
        deadline, delay = time.monotonic() + timeout, 0.1
        while not (st := self._agent(vm, "guest-exec-status", pid=pid))["exited"]:
            if time.monotonic() >= deadline:
                return ExecResult(None, "", f"still running after the timeout (guest pid {pid})", True)
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
        truncated = [name for name, flag in (("stdout", "out-truncated"), ("stderr", "err-truncated")) if st.get(flag)]
        if truncated:
            raise VmError(f"guest command already ran, but {' and '.join(truncated)} was truncated; do not retry the command")
        text = lambda k: base64.b64decode(st.get(k, "")).decode("utf-8", "replace")
        return ExecResult(st.get("exitcode", -st.get("signal", 1)), text("out-data"), text("err-data"), False)

    def snapshots(self, vm: Vm, action: str, name: str) -> str:
        check_snapshot(action, name)
        argv = {"list": ["snapshot-list", vm.id, "--name"], "create": ["snapshot-create-as", vm.id, name],
                "restore": ["snapshot-revert", vm.id, name], "delete": ["snapshot-delete", vm.id, name]}[action]
        return self._virsh(*argv, timeout=600).strip()

    def qmp(self, vm: Vm, commands: list[tuple[str, dict]]) -> object:
        reply = None
        for command, arguments in commands:
            reply = _reply(self._virsh("qemu-monitor-command", vm.id, json.dumps({"execute": command, "arguments": arguments})))
        return reply

    def screenshot_ppm(self, vm: Vm) -> bytes:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "shot"
            self._virsh("screenshot", vm.id, "--file", str(path))
            data = path.read_bytes()
        if not data.startswith((b"P6", PNG_SIGNATURE)):  # qmp.screenshot passes a PNG through
            raise VmError("libvirt returned a screenshot that is neither PPM nor PNG (the display type may not support it)")
        return data

    # shortcut: agent file I/O is ~MB/s, not link speed; use the helper or scp for big files
    def transfer(self, vm: Vm, local: Path, guest_path: str, upload: bool) -> int:
        """Through the guest agent: a remote host's guests cannot reach this machine over HTTP.
        `upload` follows transfer.py (True: guest file -> `local`)."""
        handle = self._agent(vm, "guest-file-open", path=guest_path, mode="rb" if upload else "wb")
        moved = 0
        temp = None
        try:
            try:
                if upload:
                    with tempfile.NamedTemporaryFile(dir=local.parent, prefix=f".{local.name}.", delete=False) as f:
                        temp = Path(f.name)
                        eof = False
                        while not eof:
                            for r in self._batch([_agent_line(vm, "guest-file-read", handle=handle, count=CHUNK)] * BATCH):
                                data = base64.b64decode(r["buf-b64"], validate=True)
                                if len(data) != r["count"]:
                                    raise VmError(f"the guest returned {len(data)} of {r['count']} bytes")
                                f.write(data)
                                moved += len(data)
                                eof = eof or r["eof"]
                else:
                    with local.open("rb") as f:
                        while chunks := [c for c in (f.read(CHUNK) for _ in range(BATCH)) if c]:
                            lines = [_agent_line(vm, "guest-file-write", handle=handle, **{"buf-b64": base64.b64encode(c).decode()}) for c in chunks]
                            for c, r in zip(chunks, self._batch(lines)):
                                if r["count"] != len(c):
                                    raise VmError(f"the guest wrote {r['count']} of {len(c)} bytes")
                                moved += len(c)
            finally:
                self._agent(vm, "guest-file-close", handle=handle)
            if upload:
                temp.replace(local)
            return moved
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def endpoint(self, vm: Vm, ip: str, port: int) -> tuple[str, int]:
        if not self._remote:
            return ip, port
        if not self._ssh:
            raise VmError(f"reaching a guest behind {self.uri} needs a qemu+ssh:// URI")
        return "127.0.0.1", tunnel.forward(self._target, self._ssh_port, ip, port)

    def peer_ip(self, vm: Vm, ip: str) -> str:
        if not self._remote:
            from . import transfer

            return transfer.host_ip_facing(ip)
        # forwarded connections leave the libvirt host by its route to the guest (the NAT gateway, or its bridge address)
        out = tunnel.ssh_run(self._target, self._ssh_port, ["ip", "-4", "route", "get", ip])
        m = re.search(r"\bsrc (\S+)", out)
        if not m:
            raise VmError(f"cannot tell which address {self.label} uses to reach {ip}: {out.strip()[:200]!r}")
        return m.group(1)
