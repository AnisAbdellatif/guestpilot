"""Exercises the helper on a real Linux (X11) VM with the helper installed, logged in, QMP on.

Run: UTM_TEST_LINUX_VM=<name> [UTM_TEST_APP=mousepad] uv run pytest tests/test_vm_linux.py
UTM_TEST_APP is a GTK text editor that asks to save on close (title contains the capitalized name).
"""

import asyncio
import os
import time

import pytest

from guestpilot import desktop as d, guest, ops, server, utm

VM = os.environ.get("UTM_TEST_LINUX_VM", "")
APP = os.environ.get("UTM_TEST_APP", "mousepad")
pytestmark = pytest.mark.skipif(not VM, reason="set UTM_TEST_LINUX_VM to a running Linux (X11) VM with the helper installed")
res = []


def ok(name, cond, info=""):
    res.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, str(info)[:160])


async def step(name, coro, check=lambda r: True):
    t = time.monotonic()
    try:
        r = await coro
        ok(name, check(r), f"{time.monotonic() - t:.2f}s {r}")
        return r
    except Exception as e:
        ok(name, False, f"{type(e).__name__}: {e}")


async def fails(name, coro, code):
    try:
        await coro
        ok(name, False, "no error")
    except guest.HelperError as e:
        ok(name, e.code == code, e)


async def main():
    vm_id = utm.find(VM).id
    await step("info", d.vm_info(VM), lambda r: r["os"] == "linux" and r["session"] == "active")
    await step("run user", d.vm_run_user(VM, ["/bin/sh", "-c", "id -un; echo $DISPLAY; exit 3"]), lambda r: r["exit_code"] == 3 and r["stdout"].split() == ["xubuntu", ":0"])
    await step("run admin", d.vm_run_user(VM, ["/bin/sh", "-c", "id -un; echo $DISPLAY"], as_="admin"), lambda r: r["stdout"].split() == ["root", ":0"])
    await step("run system", d.vm_run_user(VM, ["/bin/sh", "-c", "id -un; echo ${DISPLAY:-none}"], as_="system"), lambda r: r["stdout"].split() == ["root", "none"])
    await step("run groups", d.vm_run_user(VM, ["id", "-G"]), lambda r: len(r["stdout"].split()) > 1)
    await fails("run missing", d.vm_run_user(VM, ["/no/such"]), 400)
    await step("run timeout", d.vm_run_user(VM, ["sleep", "5"], timeout=1), lambda r: r["timed_out"])
    await step("layout from xkb", asyncio.to_thread(guest.layout, vm_id, True), lambda r: r[1].startswith("detected from XKBLAYOUT="))
    await step("open app", d.vm_run_user(VM, [APP], wait=False), lambda r: r["pid"] > 0)
    w = await step("wait window", d.vm_wait(VM, "window", title=APP.capitalize(), timeout=20), lambda r: r["ok"])
    wins = await step("windows", d.vm_windows(VM), lambda r: APP.capitalize() in r)
    hwnd = w["window"]["hwnd"] if w and w.get("window") else None
    if hwnd:
        for a in ("maximize", "restore", "minimize", "focus"):
            await step(f"window {a}", d.vm_window(VM, hwnd, a), lambda r: r.get("ok", True))
        await step("foreground", d.vm_wait(VM, "foreground", title=APP.capitalize(), timeout=5), lambda r: r["ok"])
        await step("shot window", server.vm_screenshot(VM, hwnd=hwnd), lambda r: isinstance(r, list))
        await step("ui tree", d.vm_ui_tree(VM, hwnd, max_depth=8), lambda r: "Document" in r or "Edit" in r)
        await step("ui act set_value", d.vm_ui_act(VM, "set_value", role="Edit", value="guestpilot-agent ✓", hwnd=hwnd), lambda r: r.get("ok"))
    await step("shot full", server.vm_screenshot(VM, max_width=640), lambda r: r is not None)
    await step("clip set", server.vm_clipboard(VM, "hé ✓ linux"))
    await step("clip get", server.vm_clipboard(VM), lambda r: r == "hé ✓ linux")
    await step("ps", ops.vm_ps(VM, name=APP, sample_ms=200), lambda r: "cpu_percent" in r)
    if hwnd:
        await step("close answers the save prompt", ops.vm_close(VM, hwnd=hwnd, timeout=5), lambda r: r["dialogs"] and r["dialogs"][0]["clicked"])
    await fails("wait uac 422", d.vm_wait(VM, "uac", timeout=1), 422)
    j = await step("job start", ops.vm_job_start(VM, ["/bin/sh", "-c", "for i in 1 2 3; do echo line$i; sleep 1; done; exit 7"]), lambda r: r["id"])
    if j:
        await step("job log", ops.vm_job_log(VM, j["id"], wait=10), lambda r: "line1" in r["text"])
        await asyncio.sleep(4)
        await step("job done", ops.vm_job_log(VM, j["id"]), lambda r: not r["running"] and r["exit_code"] == 7 and "line3" in r["text"])
        await step("jobs", ops.vm_jobs(VM), lambda r: j["id"] in r)
    s = await step("sleeper", d.vm_run_user(VM, ["sleep", "300"], wait=False))
    if s:
        await step("kill", ops.vm_kill(VM, s["pid"]), lambda r: r["ok"])
        await step("wait exit", d.vm_wait(VM, "process_exit", pid=s["pid"], timeout=5), lambda r: r["ok"])
    j2 = await step("job2 start", ops.vm_job_start(VM, ["sleep", "300"]))
    if j2:
        await step("job stop", ops.vm_job_stop(VM, j2["id"]), lambda r: not r["running"])
    await step("ready", ops.vm_ready(VM, timeout=10), lambda r: r["ready"])
    print(f"\n{sum(c for _, c in res)}/{len(res)} passed")
    assert all(c for _, c in res), [n for n, c in res if not c]


def test_vm_linux():
    asyncio.run(main())
