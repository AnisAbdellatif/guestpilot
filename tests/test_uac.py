import asyncio
import base64

import pytest
from mcp.server.mcpserver import Image

from guestpilot import desktop, guest, qmp, utm, vms


@pytest.fixture
def keys(monkeypatch):
    sent = []
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    monkeypatch.setattr(qmp, "send_keys", lambda vm_id, combos: sent.append(combos))
    monkeypatch.setattr(qmp, "screenshot", lambda vm_id: b"\x89PNG-qmp")
    return sent


def helper_says(monkeypatch, error):
    def call(vm, method, path, body=None, query=None, timeout=60):
        raise error

    monkeypatch.setattr(guest, "call", call)


@pytest.mark.parametrize(
    "error",
    [guest.HelperError("helper 503: busy", 503), guest.HelperError("helper not running", None)],
)
def test_uac_falls_back_to_qmp_keys_when_the_helper_is_down_or_5xx(keys, monkeypatch, error):
    helper_says(monkeypatch, error)
    assert asyncio.run(desktop.vm_uac("vm", "allow"))["via"] == "qmp"
    assert asyncio.run(desktop.vm_uac("vm", "deny"))["via"] == "qmp"
    assert keys == [["left", "ret"], ["esc"]]
    shot, note = asyncio.run(desktop.vm_uac("vm", "inspect"))
    assert isinstance(shot, Image) and "QMP fallback" in note


@pytest.mark.parametrize("code", [404, 409])
def test_uac_4xx_is_an_error_and_sends_no_keys(keys, monkeypatch, code):
    helper_says(monkeypatch, guest.HelperError(f"helper {code}: no UAC prompt", code))
    with pytest.raises(utm.UtmError, match="no UAC prompt"):
        asyncio.run(desktop.vm_uac("vm", "allow"))
    assert keys == []


def test_uac_inspect_returns_the_screenshot_and_the_json(monkeypatch):
    png = b"\x89PNG-helper"
    reply = {"program": "cmd", "screenshot": base64.b64encode(png).decode()}
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    seen = {}
    monkeypatch.setattr(guest, "call", lambda vm, m, p, body=None, *a: seen.update(path=p, body=body) or reply)
    shot, text = asyncio.run(desktop.vm_uac("vm", "inspect", timeout=4))
    assert shot.data == png and text == '{"program":"cmd"}'
    assert seen == {"path": "/uac", "body": {"action": "inspect", "timeout_ms": 4000}}


def test_run_user_passes_as_on_the_wire(monkeypatch):
    seen = {}
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    monkeypatch.setattr(guest, "call", lambda vm, m, p, body=None, *a: seen.update(body=body) or {"pid": 1})
    asyncio.run(desktop.vm_run_user("vm", ["cmd.exe"], as_="admin"))
    assert seen["body"]["as"] == "admin"
    asyncio.run(desktop.vm_run_user("vm", ["cmd.exe"]))
    assert seen["body"]["as"] == "user"


def test_uac_tool_is_registered():
    from guestpilot import server

    assert "vm_uac" in {t.name for t in asyncio.run(server.mcp.list_tools())}


@pytest.mark.parametrize("code", [400, 403, 422])
def test_uac_other_4xx_never_fall_back_to_keys(keys, monkeypatch, code):
    helper_says(monkeypatch, guest.HelperError(f"helper {code}: refused", code))
    with pytest.raises(guest.HelperError) as e:
        asyncio.run(desktop.vm_uac("vm", "deny"))
    assert e.value.code == code and keys == []


def test_uac_fallback_rejects_an_unknown_action_without_keys(keys, monkeypatch):
    helper_says(monkeypatch, guest.HelperError("helper not running", None))
    with pytest.raises(utm.UtmError, match="unknown action"):
        asyncio.run(desktop.vm_uac("vm", "maybe"))
    assert keys == []


@pytest.mark.parametrize("code", [403, 409])
def test_run_user_surfaces_identity_and_session_errors(monkeypatch, code):
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    helper_says(monkeypatch, guest.HelperError(f"helper {code}: not an administrator", code))
    with pytest.raises(guest.HelperError, match="not an administrator") as e:
        asyncio.run(desktop.vm_run_user("vm", ["cmd.exe"], as_="admin"))
    assert e.value.code == code


def test_uac_probes_the_helper_briefly_before_the_long_wait(keys, monkeypatch):
    calls = []

    def call(vm, method, path, body=None, query=None, timeout=60):
        calls.append((path, timeout))
        if path == "/info":
            raise guest.HelperError("helper did not answer within 3s")
        raise AssertionError("/uac must not be tried with a dead helper")

    monkeypatch.setattr(guest, "call", call)
    assert asyncio.run(desktop.vm_uac("vm", "deny"))["via"] == "qmp"
    assert calls == [("/info", 3)] and keys == [["esc"]]


@pytest.mark.parametrize(
    "uac_error",
    [
        guest.HelperError("helper 500: internal error", 500),
        guest.HelperError("helper did not answer within 40s", None),
    ],
)
def test_uac_does_not_fall_back_to_qmp_when_info_succeeded(keys, monkeypatch, uac_error):
    calls = []

    def call(vm, method, path, body=None, query=None, timeout=60):
        calls.append((method, path, timeout))
        if path == "/info":
            return {"session": "uac"}
        raise uac_error

    monkeypatch.setattr(guest, "call", call)
    with pytest.raises(guest.HelperError) as exc:
        asyncio.run(desktop.vm_uac("vm", "allow", timeout=10))
    assert exc.value is uac_error
    assert calls == [("GET", "/info", 3), ("POST", "/uac", 40)]
    assert keys == []
