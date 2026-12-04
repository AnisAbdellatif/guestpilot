"""Exercises every helper endpoint on a real VM. Run with UTM_TEST_VM=<vm name> uv run pytest tests/vm_smoke.py.

Close leftover Notepad windows first: Notepad restores unsaved tabs, which breaks the checks.
"""

import asyncio
import os
import tempfile
import time

import pytest

from guestpilot import desktop as d, guest, server, utm

VM = os.environ.get("UTM_TEST_VM", "")
pytestmark = pytest.mark.skipif(not VM, reason="set UTM_TEST_VM to a running Windows VM with the helper installed")
res = []
def ok(name, cond, info=''):
    res.append((name, bool(cond))); print(('PASS ' if cond else 'FAIL ') + name, str(info)[:150])
async def step(name, coro, check=lambda r: True, show=lambda r: r):
    t = time.monotonic()
    try:
        r = await coro; ok(name, check(r), f'{time.monotonic()-t:.2f}s {show(r)}'); return r
    except Exception as e:
        ok(name, False, f'{type(e).__name__}: {e}'); return None
async def main():
    vm_id = utm.find(VM).id
    i = await step('info', d.vm_info(VM), lambda r: r['session']=='active', lambda r: (r['hkl'], r['screens'], r['foreground']['title']))
    await step('layout', asyncio.to_thread(guest.layout, vm_id, True), lambda r: r[0]=='de')
    await step('run wait', d.vm_run_user(VM, ['cmd.exe','/c','echo hi & exit 3'], show=False), lambda r: r['exit_code']==3 and 'hi' in r['stdout'])
    r = await step('run notepad', d.vm_run_user(VM, ['notepad.exe'], wait=False), lambda r: r.get('pid'))
    w = await step('wait window', d.vm_wait(VM, 'window', process='notepad.exe', timeout=20), lambda r: r['ok'], lambda r: r.get('window',{}).get('title'))
    hw = w['window']['hwnd'] if w and w.get('ok') else None
    await step('windows', d.vm_windows(VM), lambda r: 'otepad' in r, lambda r: r[:120])
    await step('focus', d.vm_window(VM, hw, 'focus'), lambda r: r.get('ok'))
    await step('ui tree', d.vm_ui_tree(VM, hw, max_depth=6), lambda r: 'Document' in r, lambda r: len(r))
    await step('ui act set_value', d.vm_ui_act(VM, 'set_value', role='Document', value='guestpilot-agent ✓ äöü', hwnd=hw), lambda r: r.get('ok'))
    await step('wait screen_change(timeout ok)', d.vm_wait(VM, 'screen_change', timeout=3), lambda r: 'ok' in r)
    await step('clipboard set', asyncio.to_thread(guest.set_clipboard, vm_id, 'clip ✓ 日本 😀'))
    await step('clipboard get', asyncio.to_thread(guest.get_clipboard, vm_id), lambda r: r=='clip ✓ 日本 😀')
    shot = await step('screenshot full', server.vm_screenshot(VM), lambda r: r is not None, lambda r: type(r))
    png, hdr = await asyncio.to_thread(guest.screenshot, vm_id, hw, 400)
    open(os.path.join(tempfile.gettempdir(), 'smoke_win.png'),'wb').write(png)
    ok('screenshot window', png[:4]==b'\x89PNG', hdr)
    await step('minimize', d.vm_window(VM, hw, 'minimize'), lambda r: r.get('ok'))
    await step('restore', d.vm_window(VM, hw, 'restore'), lambda r: r.get('ok'))
    await step('close', d.vm_window(VM, hw, 'close'), lambda r: r.get('ok'))
    await asyncio.sleep(0.7)
    try: print('dont-save:', await d.vm_ui_act(VM, 'invoke', name="Don't save", role='Button', hwnd=hw))
    except Exception as e: print('no save prompt:', str(e)[:80])
    g = await step('wait window_gone', d.vm_wait(VM, 'window_gone', process='notepad.exe', timeout=10), lambda r: r['ok'])
    if g and not g['ok']:
        print(await d.vm_ui_tree(VM, max_depth=4))
    await step('wait process_exit', d.vm_wait(VM, 'process_exit', pid=r['pid'] if r else 0, timeout=10), lambda r: r['ok'])
    print(f"\n{sum(p for _,p in res)}/{len(res)} passed")
    assert all(p for _, p in res), [n for n, p in res if not p]


def test_vm_smoke():
    asyncio.run(main())
