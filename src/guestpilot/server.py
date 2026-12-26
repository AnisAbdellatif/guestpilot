"""MCP tools for driving virtual machines (QEMU backend for everything past lifecycle)."""

import asyncio
import time
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer

from . import desktop, guest, keys, ops, qmp, utm, vms

mcp = MCPServer(
    "guestpilot",
    instructions=(
        "Drive virtual machines (UTM on this Mac, libvirt local or over ssh); name@host picks one when a name is ambiguous. vm_exec runs commands through the guest agent "
        "(as SYSTEM/root, no desktop): use it for shell work. On Windows and Linux (X11) guests run "
        "vm_helper_install once: it puts a helper in the guest (SYSTEM inside the logged-in user's "
        "session on Windows; root with the user's desktop env on Linux). "
        "Then prefer, over keystrokes and pixel clicks: vm_run_user (start GUI apps; as_=\"admin\" "
        "starts them elevated with no prompt), vm_windows / vm_window, vm_ui_tree and vm_ui_act "
        "(read and drive controls by name: UI Automation on Windows, elevated windows included; AT-SPI on Linux), "
        "vm_wait (instead of sleeping; for_=\"uac\" waits for a UAC prompt, Windows only), vm_uac (Windows only: inspect / allow "
        "/ deny a UAC prompt with the helper; without it only screenshot inspection is available; "
        "to test the real flow start the program with Start-Process -Verb RunAs "
        "as the user, then vm_uac), vm_clipboard / vm_paste, and vm_screenshot (hwnd= for one window, "
        "max_width= to shrink; it also shows the lock screen). For raw input use vm_key / vm_type / vm_click with coordinates from the latest "
        "full-screen screenshot; those need QMP, enabled once per UTM VM with vm_enable_qmp (libvirt VMs have it built in). vm_type "
        "follows the guest's keyboard layout; for long or non-typable text use vm_paste. "
        "Operating the guest: reboot with vm_reboot, never reboot/shutdown /r inside the guest (UTM often hangs on a warm reset); "
        "vm_ready after vm_start or a QMP change (waits for the agent, "
        "and with the helper installed for a logged-in, active session). For anything slower than a "
        "minute (builds, installers, servers) use vm_job_start and follow it with vm_job_log "
        "(wait=N, pass next_offset back) instead of a long vm_exec timeout; vm_jobs lists them, "
        "vm_job_stop kills one. vm_ps / vm_kill list and kill processes; vm_events reads Windows event "
        "logs and vm_tail the end of a text file (agent only, no helper). To close a window use "
        "vm_close, not vm_window close plus clicking the save prompt yourself: it answers verified "
        "in-target prompts (\"Don't save\" by default), leaves ambiguous external dialogs open, "
        "and only kills remaining processes when targeting is safe."
    ),
)

_screen: dict[str, tuple[int, int]] = {}  # VM id -> size of its latest screenshot


def _run(fn, *args):
    return asyncio.to_thread(fn, *args)


def _size(vm_id: str) -> tuple[int, int]:
    if vm_id not in _screen:
        _screen[vm_id] = qmp.png_size(qmp.screenshot(vm_id))
    return _screen[vm_id]


@mcp.tool()
async def vm_list() -> list[dict]:
    """All VMs (UTM and libvirt) with id, name, status (stopped/started/paused/...), backend (qemu/apple/libvirt) and host (utm, or the libvirt host).
    Does not open UTM: while it is closed, one row without id and name says its VMs are not listed."""
    return [vars(v) for v in await _run(vms.list_vms)]


@mcp.tool()
async def vm_start(vm: str, wait_for_agent: bool = True, timeout: int = 180) -> str:
    """Starts (or resumes) a VM by name or UUID. With wait_for_agent, returns once the guest
    agent answers, i.e. once vm_exec will work."""
    await _run(vms.start, vm)
    guest.forget((await _run(vms.find, vm)).id)
    if not wait_for_agent:
        return "started"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if await _run(vms.ips, vm):
                return "started; guest agent ready"
        except vms.VmError:
            pass
        await asyncio.sleep(3)
    return f"started, but the guest agent did not answer within {timeout}s"


@mcp.tool()
async def vm_stop(vm: str, method: str = "request") -> str:
    """Stops a VM. method: request (guest shutdown), force (power off), kill (kill QEMU)."""
    await _run(vms.stop, vm, method)
    guest.forget((await _run(vms.find, vm)).id)
    return "stop sent"


@mcp.tool()
async def vm_ip(vm: str) -> list[str]:
    """The guest's IP addresses, IPv4 first (asks the guest agent)."""
    return await _run(vms.ips, vm)


@mcp.tool()
async def vm_exec(vm: str, argv: list[str], timeout: int = 60) -> dict:
    """Runs a program in the guest and returns exit_code, stdout and stderr.
    argv[0] is the executable (full path or on PATH), e.g. ["cmd.exe", "/c", "dir C:\\\\"] or
    ["/bin/sh", "-c", "uname -a"]. Runs as the guest agent's user (SYSTEM on Windows, root on
    Linux) without a desktop, so GUI programs started here are invisible. If it outlives
    `timeout` seconds it keeps running and timed_out is true."""
    return vars(await _run(vms.execute, vm, argv, timeout))


async def _push_pull(verb: str, vm: str, local: Path, guest_path: str, upload: bool) -> str:
    return f"{verb} {await _run(vms.transfer, vm, local, guest_path, upload)} bytes"


@mcp.tool()
async def vm_push(vm: str, local_path: str, guest_path: str) -> str:
    """Copies a host file into the guest (UTM: over HTTP on the VM network, needs curl in the guest, built
    into Windows 10+; libvirt: through the guest agent, slow for large files). guest_path is the full destination file path. Guest-side curl runs
    via the guest agent (SYSTEM on Windows, root dropping privileges to the path owner on Linux),
    so avoid pushing through lower-trust directories."""
    local = Path(local_path).expanduser()
    if not local.is_file():
        raise vms.VmError(f"{local} is not a file")
    return await _push_pull("pushed", vm, local, guest_path, upload=False)


@mcp.tool()
async def vm_pull(vm: str, guest_path: str, local_path: str) -> str:
    """Copies a guest file to the host (same mechanism as vm_push: guest-side curl runs via the
    guest agent as SYSTEM on Windows or root dropping privileges to the path owner on Linux, so
    avoid pulling through lower-trust directories)."""
    local = Path(local_path).expanduser()
    local.parent.mkdir(parents=True, exist_ok=True)
    return await _push_pull("pulled", vm, local, guest_path, upload=True)


@mcp.tool()
async def vm_screenshot(vm: str, hwnd: int | None = None, max_width: int | None = None) -> Image | list:
    """The guest's screen as a PNG at native resolution; vm_click coordinates refer to a full-screen
    shot. On guests with the helper (vm_helper_install; Windows, Linux X11) it needs no QMP and takes hwnd (one
    window, from vm_windows) and max_width (downscale to save tokens; a text note then gives the
    origin and scale to map image pixels back to screen pixels). Without the helper: QMP, full screen."""
    vm_id = (await _run(vms.find, vm)).id
    try:
        png, h = await _run(guest.screenshot, vm_id, hwnd, max_width)
    except vms.VmError:
        if hwnd is not None or max_width is not None:
            raise
        png = await _run(qmp.screenshot, vm_id)
        _screen[vm_id] = qmp.png_size(png)
        return Image(data=png, format="png")
    scale, origin = float(h["x-scale"]), (int(h["x-origin-x"]), int(h["x-origin-y"]))
    if hwnd is None and scale == 1:
        _screen[vm_id] = qmp.png_size(png)
    if hwnd is None and scale == 1 and origin == (0, 0):
        return Image(data=png, format="png")
    note = f"image origin on screen: {origin}, scale {scale:g}: screen = origin + image / {scale:g}"
    return [Image(data=png, format="png"), note]


@mcp.tool()
async def vm_key(vm: str, combos: list[str]) -> str:
    """Presses key combos in order. Each combo is QEMU qcodes joined by '-': 'ret', 'esc', 'tab',
    'f5', 'up', 'ctrl-c', 'alt-f4', 'meta_l-r' (Win+R), 'ctrl-alt-delete', 'shift-tab'. macOS guests
    (helper, needs Accessibility): the same names; meta/cmd = Command, alt = Option, e.g. 'cmd-space'."""
    vm_id = (await _run(vms.find, vm)).id
    if await _run(guest.is_mac, vm_id):
        await _run(guest.call, vm_id, "POST", "/input", {"action": "key", "combos": combos})
    else:
        await _run(qmp.send_keys, vm_id, combos)
    return f"pressed {len(combos)}"


@mcp.tool()
async def vm_type(vm: str, text: str, layout: str = "auto") -> str:
    """Types text (newline = Enter) as keystrokes on the guest's keyboard layout, detected
    automatically (or pass e.g. layout="de"). For long text or characters the layout lacks,
    use vm_paste."""
    v = await _run(vms.find, vm)
    if await _run(guest.is_mac, v.id):  # the helper types Unicode directly, whatever the layout
        await _run(guest.call, v.id, "POST", "/input", {"action": "type", "text": text})
        return f"typed {len(text)} characters"
    note = "given"
    if layout == "auto":
        layout, note = await _run(guest.layout, v.id)
    await _run(qmp.send_keys, v.id, keys.combos_for(text, layout))
    return f"typed {len(text)} characters with layout {layout} ({note})"


@mcp.tool()
async def vm_layout(vm: str) -> str:
    """Re-detects the guest's keyboard layout (vm_type caches it for a minute)."""
    name, note = await _run(guest.layout, (await _run(vms.find, vm)).id, True)
    return f"{name} ({note})"


@mcp.tool()
async def vm_paste(vm: str, text: str) -> str:
    """Puts text (any Unicode, any length) on the logged-in user's clipboard and presses
    Ctrl+V / Cmd+V in the focused window in one helper call; works on Windows, Linux (X11) and
    macOS guests (needs vm_helper_install once)."""
    v = await _run(vms.find, vm)
    try:
        r = await _run(guest.call, v.id, "POST", "/paste", {"text": text})
    except guest.HelperError as e:
        if e.code == 404:
            raise vms.VmError(
                "the guest helper is too old for vm_paste: run vm_helper_install"
            ) from e
        raise
    msg = f"pasted {len(text)} characters"
    if r.get("clipboard_changed"):
        msg += " (warning: the clipboard changed right after the paste; check the result)"
    return msg


@mcp.tool()
async def vm_clipboard(vm: str, text: str | None = None) -> str:
    """Reads the logged-in user's clipboard, or sets it when text is given (no paste).
    Windows and Linux (X11) guests, needs vm_helper_install once."""
    vm_id = (await _run(vms.find, vm)).id
    if text is None:
        return await _run(guest.get_clipboard, vm_id)
    await _run(guest.set_clipboard, vm_id, text)
    return f"clipboard set ({len(text)} characters)"


@mcp.tool()
async def vm_helper_install(vm: str) -> str:
    """Installs (or updates) and starts the helper in a Windows, Linux or macOS guest (macOS: a LaunchAgent as the user; needs SSH, see README). Windows: a SYSTEM
    scheduled task (at boot) that keeps a SYSTEM process in the logged-in user's session. Linux: the
    systemd unit guestpilot-agent (root, X11 session env). It serves HTTP on the VM network behind a
    random token. It powers vm_run_user, vm_windows, vm_window,
    vm_ui_tree, vm_ui_act, vm_wait, vm_info, vm_uac, vm_clipboard/vm_paste, helper screenshots and
    the live keyboard layout for vm_type."""
    return await _run(guest.install_helper, (await _run(vms.find, vm)).id)


@mcp.tool()
async def vm_helper_uninstall(vm: str) -> str:
    """Removes the helper from a Windows, Linux or macOS guest: stops it, deletes the scheduled
    task / systemd unit / LaunchAgent and the firewall rule vm_helper_install made, and removes
    the helper's files (binary, token, cert, and on macOS the jobs folder)."""
    return await _run(guest.uninstall_helper, (await _run(vms.find, vm)).id)


@mcp.tool()
async def vm_click(vm: str, x: int, y: int, button: str = "left", double: bool = False) -> str:
    """Clicks at (x, y) in the latest screenshot's pixels. button: left, right or middle.
    Needs an absolute pointer in the guest (UTM's default USB tablet)."""
    vm_id = (await _run(vms.find, vm)).id
    if await _run(guest.is_mac, vm_id):
        body = {"action": "click", "x": x, "y": y, "button": button, "count": 2 if double else 1}
        await _run(guest.call, vm_id, "POST", "/input", body)
    else:
        await _run(qmp.pointer, vm_id, x, y, await _run(_size, vm_id), button, 2 if double else 1)
    return f"clicked {button} at ({x}, {y})"


@mcp.tool()
async def vm_scroll(vm: str, x: int, y: int, clicks: int) -> str:
    """Scrolls the wheel at (x, y); positive clicks scroll down, negative up."""
    vm_id = (await _run(vms.find, vm)).id
    if await _run(guest.is_mac, vm_id):
        await _run(guest.call, vm_id, "POST", "/input", {"action": "scroll", "x": x, "y": y, "clicks": clicks})
        return f"scrolled {clicks}"
    button = "wheel-down" if clicks > 0 else "wheel-up"
    await _run(qmp.pointer, vm_id, x, y, await _run(_size, vm_id), button, abs(clicks))
    return f"scrolled {clicks}"


@mcp.tool()
async def vm_snapshot(vm: str, action: str, name: str = "") -> str:
    """Snapshots: action list | create | restore | delete. A running QEMU VM is saved with its
    running state. delete has no confirmation."""
    out = await _run(vms.snapshots, vm, action, name)
    if action == "restore":
        guest.forget((await _run(vms.find, vm)).id)
    return out or ("no snapshots" if action == "list" else "done")


@mcp.tool()
async def vm_enable_qmp(vm: str) -> str:
    """Configures the private unix-socket QMP argument that screenshots and input need (replaces
    older TCP QMP arguments). The VM must be stopped; start or restart it afterwards."""
    v = await _run(vms.find, vm)
    if not vms.backend_of(v).qmp_needs_setup:
        return "QMP is built in for libvirt VMs; nothing to do"
    if v.backend != "qemu":
        raise vms.VmError("QMP needs a QEMU-backend VM; Apple Virtualization VMs have no QEMU monitor")
    arg = qmp.qemu_arg(v.id)
    if v.status != "stopped":
        raise vms.VmError(f"stop the VM first (it is {v.status}); UTM only edits stopped VMs. Argument: {arg}")
    result = await _run(utm.set_qmp_arg, vm, arg)
    return f"{result}: {arg}"


for _tool in desktop.TOOLS + ops.TOOLS:
    mcp.add_tool(_tool)


def main() -> None:
    mcp.run()
