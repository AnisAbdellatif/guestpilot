"""QEMU monitor (QMP) over a private unix socket: screenshots, keyboard and mouse.

UTM tunnels its own QMP connection through SPICE, which outside clients can't share, so each
VM gets an extra `-qmp unix:<path>,server,nowait` argument (see `qemu_arg`). QMP has no
authentication: placing the socket inside QEMUHelper's 0700 app container satisfies QEMU's
sandbox and isolates it from other local users; every session also checks `query-uuid`.
"""

import hashlib
import json
import socket
import time
import uuid
import zlib
from pathlib import Path

from . import vms

# QEMU runs sandboxed in the QEMUHelper XPC service and may only create files in its own
# 0700 container (protected by macOS app-container rules).
SOCK_DIR = Path.home() / "Library/Containers/com.utmapp.QEMUHelper/Data/tmp"
# QEMU runs in the QEMUHelper XPC service and may only write inside its own container.
EXCHANGE = Path.home() / "Library/Containers/com.utmapp.QEMUHelper/Data/Documents/guestpilot"
# QEMU applies keys at ~50 ms per combo on a TCG guest; the QMP reply comes before that.
# shortcut: fixed estimate, a slower guest still lags behind (raise it if typed text trails the reply)
DRAIN_PER_COMBO = 0.06
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ABS_MAX = 0x7FFF  # QMP absolute axes run 0..32767 across the screen


class QmpError(RuntimeError):
    pass


def sock_path(vm_id: str) -> Path:
    """Deterministic per-VM unix socket path inside QEMUHelper's private container."""
    path = SOCK_DIR / f"q{hashlib.sha256(vm_id.lower().encode()).hexdigest()[:16]}.sock"
    raw = str(path)
    if any(ch.isspace() or ch == "," for ch in raw):
        raise QmpError(f"QMP socket path {raw!r} contains whitespace or ',' (unsupported by QEMU option syntax)")
    if len(raw.encode()) > 103:
        raise QmpError(
            f"QMP socket path {raw!r} exceeds macOS sun_path limit of 103 bytes (home path too long)"
        )
    return path


def qemu_arg(vm_id: str) -> str:
    return f"-qmp unix:{sock_path(vm_id)},server,nowait"


def execute(vm_id: str, command: str, arguments: dict | None = None) -> object:
    """Runs one QMP command and returns its `return` value."""
    return run(vm_id, [(command, arguments or {})])


def run(vm_id: str, commands: list[tuple[str, dict]]) -> object:
    """Runs commands in one QMP session on whichever backend owns the VM; returns the last reply."""
    return vms.qmp_run(vm_id, commands)


def _socket_run(vm_id: str, commands: list[tuple[str, dict]], timeout: float = 15) -> object:
    """UTM's transport: one session on the VM's private unix socket (QEMU serves one client at a time)."""
    path = sock_path(vm_id)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(path))
    except OSError as e:
        sock.close()
        raise QmpError(
            f"QMP not reachable at {path} ({e}). Run vm_enable_qmp (it moves QMP to a private socket), then restart the VM."
        ) from e
    reply = None
    with sock, sock.makefile("rw", encoding="utf-8") as f:
        _read_reply(f)  # greeting
        for name, args in [("qmp_capabilities", {}), ("query-uuid", {}), *commands]:
            f.write(json.dumps({"execute": name, "arguments": args}) + "\n")
            f.flush()
            reply = _read_reply(f)
            if name == "query-uuid":
                got = reply.get("UUID") if isinstance(reply, dict) else None
                if not isinstance(got, str) or got.lower() != vm_id.lower():
                    raise QmpError(f"QMP socket answers for VM {got}, expected {vm_id}; refusing to send input")
    return reply


def _read_reply(f) -> object:
    while True:
        line = f.readline(1 << 20)
        if not line:
            raise QmpError("QMP connection closed")
        if not line.endswith("\n"):
            raise QmpError("QMP reply line too large")
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise QmpError(f"invalid QMP reply: expected object, got {type(msg).__name__}")
            if "error" in msg:
                err = msg["error"]
                if not isinstance(err, dict):
                    raise QmpError(f"invalid QMP error: {err!r}")
                raise QmpError(f"{err.get('class')}: {err.get('desc')}")
            if "return" in msg or "QMP" in msg:
                return msg.get("return")
        except (ValueError, TypeError, AttributeError) as e:
            raise QmpError(f"invalid QMP reply: {e}") from e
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
