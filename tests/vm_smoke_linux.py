"""Exercises the helper on a real Linux (X11) VM. Run: UTM_TEST_VM=<name> uv run python tests/vm_smoke_linux.py"""

import asyncio
import os
import time

from utm_mcp import desktop as d, guest, ops, server, utm

VM = os.environ.get("UTM_TEST_VM", "Xubuntu")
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
    app = await step("open terminal", d.vm_run_user(VM, ["xfce4-terminal", "--disable-server", "--title", "smoke"], wait=False), lambda r: r["pid"] > 0)
    w = await step("wait window", d.vm_wait(VM, "window", title="smoke", timeout=20), lambda r: r["ok"])
    wins = await step("windows", d.vm_windows(VM), lambda r: "smoke" in r)
    hwnd = w["window"]["hwnd"] if w and w.get("window") else None
    if hwnd:
        for a in ("maximize", "restore", "minimize", "focus"):
            await step(f"window {a}", d.vm_window(VM, hwnd, a), lambda r: r.get("ok", True))
        await step("foreground", d.vm_wait(VM, "foreground", title="smoke", timeout=5), lambda r: r["ok"])
        await step("shot window", server.vm_screenshot(VM, hwnd=hwnd), lambda r: isinstance(r, list))
    await step("shot full", server.vm_screenshot(VM, max_width=640), lambda r: r is not None)
    await step("clip set", server.vm_clipboard(VM, "hé ✓ linux"))
    await step("clip get", server.vm_clipboard(VM), lambda r: r == "hé ✓ linux")
    await step("ps", ops.vm_ps(VM, name="xfce4-terminal", sample_ms=200), lambda r: "cpu_percent" in r and "xubuntu" in r)
    if hwnd:
        await step("close", ops.vm_close(VM, hwnd=hwnd, timeout=3), lambda r: r["closed"] or r["killed"])
    await fails("ui tree 422", d.vm_ui_tree(VM), 422)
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


asyncio.run(main())
