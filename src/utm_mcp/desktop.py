"""MCP tools backed by the in-guest helper (Windows, Linux X11 and macOS): run programs, windows, UI Automation, waits, UAC.

Plain async functions; server.py registers them. They work without QMP but need
vm_helper_install once per VM.
"""

import asyncio
import base64
import json

from mcp.server.mcpserver import Image

from . import guest, qmp, utm


async def _call(vm: str, method: str, path: str, body: dict | None = None, timeout: float = 60) -> dict | list:
    vm_id = (await asyncio.to_thread(utm.find, vm)).id
    return await asyncio.to_thread(guest.call, vm_id, method, path, body, None, timeout)


def _compact(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def vm_run_user(
    vm: str, argv: list[str], wait: bool = True, timeout: int = 60, show: bool = True, as_: str = "user"
) -> dict:
    """Runs a program in the guest's desktop session (unlike vm_exec, which has no desktop). Use
    it to open GUI apps: argv ["notepad.exe"], wait=False. With wait=True returns pid, exit_code,
    stdout, stderr, timed_out (a program that outlives `timeout` seconds keeps running); with
    wait=False only the pid. show=False hides the console window. argv[0] is the executable, no
    shell: use ["cmd.exe", "/c", "..."] (Windows) or ["/bin/sh", "-c", "..."] for shell syntax.
    as_ picks the identity. Windows: "user" (default) the logged-in user, normal rights; "admin" the
    same user elevated (no UAC prompt appears; 403 if they are not an administrator); "system"
    NT AUTHORITY\\SYSTEM. Linux: "user" the session user with their desktop env; "admin" root with
    that desktop env (HOME=/root); "system" root without a desktop. Linux needs a graphical
    session for user/admin; show is ignored. GUI windows started with as_="admin" (Linux X11) or
    as_="system" (Windows) share the logged-in console/desktop session, where user processes can
    interact with them; keep them short-lived and close them promptly with vm_close or vm_kill."""
    body = {"argv": argv, "wait": wait, "timeout_ms": timeout * 1000, "show": show, "as": as_}
    return await _call(vm, "POST", "/run", body, timeout + 30)


async def vm_windows(vm: str) -> str:
    """Lists the visible top-level windows, front first: hwnd, title, class, pid, process, x, y,
    width, height, focused, minimized, maximized (physical screen pixels). Use the hwnd with
    vm_window, vm_ui_tree, vm_ui_act and vm_screenshot. Linux: X11 only (hwnd = X window id);
    Wayland returns an error. macOS: hwnd = CGWindowID; titles need Screen Recording granted to the helper."""
    return _compact(await _call(vm, "GET", "/windows"))


async def vm_window(vm: str, hwnd: int, action: str) -> dict:
    """Acts on a window from vm_windows. action: focus (restores it first, then brings it to the
    front; ok=false if Windows refuses), minimize, maximize, restore, close (polite WM_CLOSE: an
    app may ask to save first). Linux: X11 only, via the window manager."""
    return await _call(vm, "POST", "/window", {"hwnd": hwnd, "action": action})


async def vm_ui_tree(vm: str, hwnd: int | None = None, max_depth: int = 8, max_nodes: int = 400) -> str:
    """The UI Automation tree of a window (default: the foreground one) as compact JSON: role,
    name, id (AutomationId), class, x, y, width, height, enabled, focused, offscreen, value,
    children. Empty fields are left out; truncated=true at the root means max_nodes was hit.
    Read controls and their text exactly this way instead of screenshots when possible.
    Windows, Linux (AT-SPI) and macOS (Accessibility API; needs that permission granted to the helper)."""
    body = {"hwnd": hwnd, "max_depth": max_depth, "max_nodes": max_nodes}
    return _compact(await _call(vm, "POST", "/ui/tree", {k: v for k, v in body.items() if v is not None}, 120))


async def vm_ui_act(
    vm: str,
    action: str,
    name: str | None = None,
    role: str | None = None,
    id: str | None = None,
    nth: int = 0,
    value: str | None = None,
    hwnd: int | None = None,
) -> dict:
    """Finds the nth element (depth-first) of a window (default: foreground) whose name (exact,
    case-insensitive), role (e.g. Button, Edit) and id (AutomationId) match the given ones, and
    acts on it through UI Automation, with no coordinates. action: invoke (click a button or
    menu item), set_value (needs value; text boxes), toggle, select, expand, collapse, focus.
    If nothing matches, the error lists candidate elements. Windows, Linux and macOS (roles are
    UIA-like names: Button, Edit, Text, CheckBox...)."""
    body = dict(action=action, name=name, role=role, id=id, nth=nth, value=value, hwnd=hwnd)
    return await _call(vm, "POST", "/ui/act", {k: v for k, v in body.items() if v is not None}, 120)


async def vm_wait(
    vm: str,
    for_: str,
    title: str | None = None,
    process: str | None = None,
    pid: int | None = None,
    timeout: int = 30,
) -> dict:
    """Waits (polling every 200 ms) instead of sleeping. for_: window (a visible window whose
    title contains `title` and/or whose process is `process`, e.g. "notepad.exe" appears),
    window_gone, foreground (that window is in front), process_exit (needs pid), screen_change
    (the screen changed, then stayed still), uac (a UAC consent prompt is showing; Windows only).
    Returns ok, waited_ms and the window if any; ok=false on timeout."""
    body = {"for": for_, "title": title, "process": process, "pid": pid, "timeout_ms": timeout * 1000}
    return await _call(vm, "POST", "/wait", {k: v for k, v in body.items() if v is not None}, timeout + 30)


async def vm_info(vm: str) -> dict:
    """The helper's view of the desktop: os, user, session (active / locked / uac on Windows; active /
    locked / none on Linux), desktop (Windows: Default, or Winlogon for the lock screen and UAC;
    Linux: x11 / wayland; macOS: aqua, plus permissions: accessibility and screen_recording, which must
    be true for input, windows, UI tree and screenshots), screens (x, y, width, height, primary, scale_percent), virtual screen,
    keyboard layout hkl (Windows), foreground window."""
    return await _call(vm, "GET", "/info")


_UAC_KEYS = {"allow": ["left", "ret"], "deny": ["esc"]}  # "No" has the initial focus, "Yes" sits to its left


async def vm_uac(vm: str, action: str = "inspect", timeout: int = 10) -> list | dict:
    """Windows only. Answers a UAC consent prompt (the secure desktop that screenshots and ordinary windows
    can't reach). Waits up to `timeout` seconds for one. inspect: the dialog's program, publisher,
    file, prompt_kind (consent / credentials), buttons and every text, plus a screenshot of it.
    allow / deny: clicks Yes / No and waits for the desktop to come back. Credential prompts (a
    non-admin user) can only be denied; allow is refused. To test the flow, start an elevation as the user, e.g.
    vm_run_user(["powershell.exe", "-Command", "Start-Process cmd.exe -Verb RunAs"], wait=False),
    then vm_wait(for_="uac"). Without the helper (or when /info errors with 5xx) it falls back to
    QMP keys / screenshot and says so; for admin programs without any prompt use as_="admin"."""
    vm_id = (await asyncio.to_thread(utm.find, vm)).id
    try:
        # a stopped helper drops packets (Windows firewall), so /uac alone would hang for timeout+30 s
        await _call(vm, "GET", "/info", timeout=3)
    except guest.HelperError as e:
        if e.code is not None and e.code < 500:
            raise
        return await _uac_via_qmp(vm_id, action, e)
    out = await _call(vm, "POST", "/uac", {"action": action, "timeout_ms": timeout * 1000}, timeout + 30)
    if action == "inspect":
        return [Image(data=base64.b64decode(out.pop("screenshot")), format="png"), _compact(out)]
    return out


async def _uac_via_qmp(vm_id: str, action: str, why: Exception) -> list | dict:
    note = f"helper unavailable ({why}); used the QMP fallback"
    if action == "inspect":
        return [Image(data=await asyncio.to_thread(qmp.screenshot, vm_id), format="png"), note]
    if action not in _UAC_KEYS:
        raise utm.UtmError(f"unknown action {action!r}: inspect, allow or deny")
    await asyncio.to_thread(qmp.send_keys, vm_id, _UAC_KEYS[action])
    return {"ok": True, "via": "qmp", "note": note}


TOOLS = [vm_run_user, vm_windows, vm_window, vm_ui_tree, vm_ui_act, vm_wait, vm_info, vm_uac]
