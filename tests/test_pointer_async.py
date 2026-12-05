import asyncio
import threading

import pytest

from guestpilot import guest, qmp, server, utm, vms


@pytest.mark.parametrize("tool,args,button,count", [
    (server.vm_click, (7, 9, "right", True), "right", 2),
    (server.vm_scroll, (7, 9, -3), "wheel-up", 3),
])
def test_cold_pointer_screenshot_does_not_block_loop(monkeypatch, tool, args, button, count):
    entered, release, progressed = threading.Event(), threading.Event(), threading.Event()
    watchdog_fired = threading.Event()
    calls = []
    monkeypatch.setattr(server, "_screen", {})
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
    png = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + (1280).to_bytes(4, "big") + (800).to_bytes(4, "big")

    def screenshot(vm):
        calls.append(("shot", vm))
        entered.set()
        assert release.wait(5), "watchdog failed to release fake screenshot"
        return png

    monkeypatch.setattr(qmp, "screenshot", screenshot)
    monkeypatch.setattr(qmp, "pointer", lambda *a: calls.append(("pointer", *a)))

    def watchdog():
        if not release.wait(3):
            watchdog_fired.set()
            release.set()

    guard = threading.Thread(target=watchdog)
    guard.start()

    async def exercise():
        async def other_task():
            assert await asyncio.to_thread(entered.wait, 2), "screenshot never entered"
            if not release.is_set():
                progressed.set()
            release.set()

        try:
            await asyncio.wait_for(asyncio.gather(tool("vm", *args), other_task()), 5)
            await tool("vm", *args)  # cached dimensions require no second screenshot
        finally:
            release.set()

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        guard.join(5)
    assert progressed.is_set() and not watchdog_fired.is_set()
    pointer = ("pointer", "id1", 7, 9, (1280, 800), button, count)
    assert calls == [("shot", "id1"), pointer, pointer]
    assert server._screen == {"id1": (1280, 800)}
