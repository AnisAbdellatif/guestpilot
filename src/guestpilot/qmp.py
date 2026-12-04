"""QEMU monitor (QMP) over loopback TCP: screenshots, keyboard and mouse.

UTM tunnels its own QMP connection through SPICE, which outside clients can't share, so each
VM gets an extra `-qmp tcp:127.0.0.1:<port>,server,nowait` argument (see `qemu_arg`). UTM's
sandbox refuses unix sockets outside its container; loopback TCP works and stays local.
QMP has no authentication: never bind it to anything but 127.0.0.1.
"""

import json
import socket
import time
import uuid
import zlib
from pathlib import Path

from . import vms

PORT_BASE = 4700
PORT_RANGE = 200
# QEMU runs in the QEMUHelper XPC service and may only write inside its own container.
EXCHANGE = Path.home() / "Library/Containers/com.utmapp.QEMUHelper/Data/Documents/guestpilot"
# QEMU applies keys at ~50 ms per combo on a TCG guest; the QMP reply comes before that.
# shortcut: fixed estimate, a slower guest still lags behind (raise it if typed text trails the reply)
DRAIN_PER_COMBO = 0.06
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ABS_MAX = 0x7FFF  # QMP absolute axes run 0..32767 across the screen


class QmpError(RuntimeError):
    pass


def port(vm_id: str) -> int:
    """Deterministic per-VM port, keyed on the UUID so renaming a VM doesn't move it."""
    return PORT_BASE + zlib.crc32(vm_id.encode()) % PORT_RANGE


def qemu_arg(vm_id: str) -> str:
    return f"-qmp tcp:127.0.0.1:{port(vm_id)},server,nowait"


def execute(vm_id: str, command: str, arguments: dict | None = None) -> object:
    """Runs one QMP command and returns its `return` value."""
    return run(vm_id, [(command, arguments or {})])


def run(vm_id: str, commands: list[tuple[str, dict]]) -> object:
    """Runs commands in one QMP session on whichever backend owns the VM; returns the last reply."""
    return vms.qmp_run(vm_id, commands)


def _socket_run(vm_id: str, commands: list[tuple[str, dict]], timeout: float = 15) -> object:
    """UTM's transport: one loopback TCP session (QEMU serves one client at a time)."""
    try:
        sock = socket.create_connection(("127.0.0.1", port(vm_id)), timeout=timeout)
    except OSError as e:
        raise QmpError(
            f"QMP not reachable on 127.0.0.1:{port(vm_id)} ({e}). Run vm_enable_qmp, then restart the VM."
        ) from e
    reply = None
    with sock, sock.makefile("rw", encoding="utf-8") as f:
        _read_reply(f)  # greeting
        for name, args in [("qmp_capabilities", {}), *commands]:
            f.write(json.dumps({"execute": name, "arguments": args}) + "\n")
            f.flush()
            reply = _read_reply(f)
    return reply


def _read_reply(f) -> object:
    while True:
        line = f.readline()
        if not line:
            raise QmpError("QMP connection closed")
        msg = json.loads(line)
        if "error" in msg:
            raise QmpError(f"{msg['error'].get('class')}: {msg['error'].get('desc')}")
        if "return" in msg or "QMP" in msg:
            return msg.get("return")
        # anything else is an asynchronous event: skip it


def screenshot(vm_id: str) -> bytes:
    """PNG of the guest's framebuffer at its native resolution."""
    data = vms.screenshot_ppm(vm_id)
    return data if data.startswith(PNG_SIGNATURE) else ppm_to_png(data)  # libvirt on SPICE may hand back PNG


def _screendump_ppm(vm_id: str) -> bytes:
    """UTM's screenshot: QEMU writes the PPM into the QEMUHelper container and we read it back."""
    try:
        EXCHANGE.mkdir(parents=True, exist_ok=True)
    except PermissionError as e:
        raise QmpError(
            "macOS blocks access to QEMUHelper's container, where QEMU writes screenshots. Give the app "
            "that runs this MCP server Full Disk Access (System Settings > Privacy & Security), then restart it."
        ) from e
    path = EXCHANGE / f"{uuid.uuid4().hex}.png"
    try:
        # UTM's QEMU is built without libpng ("Enable PNG support with libpng"), so ask for PPM
        _socket_run(vm_id, [("screendump", {"filename": str(path), "format": "ppm"})])
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def ppm_to_png(ppm: bytes) -> bytes:
    """Re-encodes a binary PPM (P6, 8 bit) as a PNG."""
    head = ppm.split(b"\n", 3)  # not split(): pixel data may start with a whitespace byte
    try:
        magic, size, maxval, rest = head
        w, h = map(int, size.split())
    except ValueError:
        raise QmpError("screendump returned something other than a P6 PPM") from None
    if magic != b"P6" or maxval != b"255":
        raise QmpError("screendump returned something other than an 8-bit P6 PPM")
    if len(rest) < w * h * 3:
        raise QmpError("screendump returned a truncated image")
    rows = b"".join(b"\x00" + rest[y * w * 3 : (y + 1) * w * 3] for y in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return len(data).to_bytes(4, "big") + body + zlib.crc32(body).to_bytes(4, "big")

    ihdr = w.to_bytes(4, "big") + h.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows, 3)) + chunk(b"IEND", b"")

def png_size(png: bytes) -> tuple[int, int]:
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def send_keys(vm_id: str, combos: list[str]) -> None:
    """Each combo is QEMU qcodes joined by '-', pressed together: 'ctrl-alt-delete', 'ret', 'meta_l-r'."""
    cmds = []
    for combo in combos:
        keys = [{"type": "qcode", "data": k} for k in combo.split("-") if k]
        if not keys:
            raise QmpError(f"empty key combo {combo!r}")
        cmds.append(("send-key", {"keys": keys}))
    start = time.monotonic()
    run(vm_id, cmds)
    time.sleep(max(0.0, len(cmds) * DRAIN_PER_COMBO - (time.monotonic() - start)) + 0.1)


def to_abs(x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Maps screenshot pixel coordinates to QMP's absolute axis range."""
    if not (0 <= x < width and 0 <= y < height):
        raise QmpError(f"({x}, {y}) is outside the {width}x{height} screen")
    return round(x * ABS_MAX / max(width - 1, 1)), round(y * ABS_MAX / max(height - 1, 1))


def pointer(vm_id: str, x: int, y: int, size: tuple[int, int], button: str = "", presses: int = 0) -> None:
    """Moves the absolute pointer (USB tablet) to (x, y) in screenshot pixels, then presses
    `button` (left/right/middle/wheel-up/wheel-down) `presses` times."""
    ax, ay = to_abs(x, y, *size)
    move = [{"type": "abs", "data": {"axis": "x", "value": ax}}, {"type": "abs", "data": {"axis": "y", "value": ay}}]
    cmds = [("input-send-event", {"events": move})]
    for _ in range(presses):
        for down in (True, False):
            cmds.append(("input-send-event", {"events": [{"type": "btn", "data": {"down": down, "button": button}}]}))
    run(vm_id, cmds)
