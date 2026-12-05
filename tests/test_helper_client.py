import asyncio
import hashlib
import http.server
import json
import ssl
import threading
from pathlib import Path

import pytest

from guestpilot import guest, qmp, server, utm, vms

_CERT = Path(__file__).parent / "fixtures" / "helper-cert.pem"
_KEY = Path(__file__).parent / "fixtures" / "helper-key.pem"
_FP = hashlib.sha256(ssl.PEM_cert_to_DER_cert(_CERT.read_text())).hexdigest()


@pytest.fixture
def fake_helper(monkeypatch):
    """A local stand-in for guestpilot-agent: records requests, answers by path, accepts one valid token."""
    state = {"token": "tok1", "seen": [], "connects": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def handle_any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["seen"].append((self.command, self.path, self.headers.get("Authorization"), body))
            if self.headers.get("Authorization") != f"Bearer {state['token']}":
                return self.reply(401, b'{"error":"unauthorized"}')
            if self.path.startswith("/shot"):
                return self.reply(200, b"\x89PNG-bytes", "image/png", {"X-Scale": "0.5"})
            if self.path == "/ui/act":
                return self.reply(404, b'{"error":"no element matches","candidates":[{"role":"Button","name":"OK","id":""}]}')
            self.reply(200, json.dumps({"echo": json.loads(body or b"{}")}).encode())

        do_GET = do_POST = do_PUT = handle_any

        def reply(self, code, data, kind="application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(_CERT), str(_KEY))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(guest, "PORT", srv.server_port)

    def connect(vm):
        state["connects"] += 1
        return "127.0.0.1", state["token"], _FP

    monkeypatch.setattr(guest, "_connect", connect)
    guest._conn.clear()
    guest._ep.clear()
    yield state
    srv.shutdown()
    srv.server_close()
    guest._conn.clear()
    guest._ep.clear()


def test_call_sends_bearer_token_and_json_body(fake_helper):
    out = guest.call("vm", "POST", "/run", {"argv": ["notepad.exe"]})
    assert out == {"echo": {"argv": ["notepad.exe"]}}
    method, path, auth, _ = fake_helper["seen"][0]
    assert (method, path, auth) == ("POST", "/run", "Bearer tok1")


def test_call_returns_bytes_and_headers_for_non_json(fake_helper):
    png, headers = guest.call_with_headers("vm", "GET", "/shot", query={"hwnd": 5})
    assert png == b"\x89PNG-bytes" and headers["X-Scale"] == "0.5"
    assert fake_helper["seen"][0][1] == "/shot?hwnd=5"


def test_401_drops_the_cache_and_retries_once_with_a_fresh_token(fake_helper):
    guest.call("vm", "GET", "/info")
    fake_helper["token"] = "tok2"  # the helper was reinstalled
    assert guest.call("vm", "GET", "/info") == {"echo": {}}
    assert fake_helper["connects"] == 2


def test_persistent_401_is_an_error(fake_helper, monkeypatch):
    monkeypatch.setattr(guest, "_connect", lambda vm: ("127.0.0.1", "wrong", _FP))
    with pytest.raises(utm.UtmError, match="401.*unauthorized"):
        guest.call("vm", "GET", "/info")


def test_error_replies_keep_their_details(fake_helper):
    with pytest.raises(utm.UtmError, match="404.*no element matches.*candidates.*OK"):
        guest.call("vm", "POST", "/ui/act", {"action": "invoke"})


def test_connection_refused_says_to_install_the_helper(monkeypatch):
    monkeypatch.setattr(guest, "_connect", lambda vm: ("127.0.0.1", "t", _FP))
    monkeypatch.setattr(guest, "PORT", 1)
    guest._conn.clear()
    guest._ep.clear()
    with pytest.raises(utm.UtmError, match="vm_helper_install"):
        guest.call("vm", "GET", "/info")


def test_screenshot_returns_a_scale_note_only_when_needed(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1280).to_bytes(4, "big") + (800).to_bytes(4, "big")
    shot = {"x-scale": "1.000000", "x-origin-x": "0", "x-origin-y": "0"}
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id1", vm, "started", "qemu"))
    monkeypatch.setattr(guest, "screenshot", lambda *a: (png, shot))
    server._screen.clear()
    assert not isinstance(asyncio.run(server.vm_screenshot("vm")), list)
    assert server._screen["id1"] == (1280, 800)
    shot = {"x-scale": "0.500000", "x-origin-x": "100", "x-origin-y": "50"}
    server._screen.clear()
    out = asyncio.run(server.vm_screenshot("vm", hwnd=7))
    assert isinstance(out, list) and "scale 0.5" in out[1] and "(100, 50)" in out[1]
    assert "id1" not in server._screen


def test_screenshot_falls_back_to_qmp_without_helper_but_not_for_window_shots(monkeypatch):
    def no_helper(*a):
        raise utm.UtmError("helper not installed")

    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("id2", vm, "started", "qemu"))
    monkeypatch.setattr(guest, "screenshot", no_helper)
    monkeypatch.setattr(qmp, "screenshot", lambda vm_id: b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + bytes(8))
    assert asyncio.run(server.vm_screenshot("vm")) is not None
    with pytest.raises(utm.UtmError):
        asyncio.run(server.vm_screenshot("vm", hwnd=3))


def test_all_tools_register():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"vm_run_user", "vm_windows", "vm_window", "vm_ui_tree", "vm_ui_act", "vm_wait", "vm_info"} <= names
