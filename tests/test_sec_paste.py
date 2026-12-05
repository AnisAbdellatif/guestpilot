import asyncio

import pytest

from guestpilot import guest, qmp, server, utm, vms


def _setup(monkeypatch, call_fn, backend="qemu"):
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", backend))
    monkeypatch.setattr(guest, "call", call_fn)
    monkeypatch.setattr(qmp, "send_keys", lambda *a: pytest.fail("QMP used"))
    monkeypatch.setattr(guest, "layout", lambda *a: pytest.fail("layout lookup used"))
    monkeypatch.setattr(guest, "set_clipboard", lambda *a: pytest.fail("separate set_clipboard used"))


@pytest.mark.parametrize("backend", ["qemu", "apple"])
def test_vm_paste_makes_one_helper_call_without_qmp(monkeypatch, backend):
    calls = []

    def fake_call(vm_id, method, path, body=None, **k):
        calls.append((vm_id, method, path, body))
        return {"ok": True, "clipboard_changed": False}

    _setup(monkeypatch, fake_call, backend=backend)
    out = asyncio.run(server.vm_paste("vm", "héllo"))
    assert calls == [("id1", "POST", "/paste", {"text": "héllo"})]
    assert out == "pasted 5 characters"


def test_vm_paste_warns_when_clipboard_changed(monkeypatch):
    _setup(monkeypatch, lambda *a, **k: {"ok": True, "clipboard_changed": True})
    out = asyncio.run(server.vm_paste("vm", "abc"))
    assert out == "pasted 3 characters (warning: the clipboard changed right after the paste; check the result)"


def test_vm_paste_404_suggests_reinstalling_helper(monkeypatch):
    def fake_call(*a, **k):
        raise guest.HelperError("unknown endpoint", code=404)

    _setup(monkeypatch, fake_call)
    with pytest.raises(utm.UtmError, match="the guest helper is too old for vm_paste: run vm_helper_install"):
        asyncio.run(server.vm_paste("vm", "abc"))


def test_vm_paste_propagates_non_404_helper_error(monkeypatch):
    def fake_call(*a, **k):
        raise guest.HelperError("clipboard changed before the paste; nothing was pasted", code=409)

    _setup(monkeypatch, fake_call)
    with pytest.raises(guest.HelperError) as exc:
        asyncio.run(server.vm_paste("vm", "abc"))
    assert exc.value.code == 409
