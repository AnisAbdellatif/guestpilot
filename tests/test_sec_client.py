import asyncio
import hashlib
import http.client
import json
import socket
import ssl
import threading
import time
from pathlib import Path

import pytest

from guestpilot import guest, ops, server, utm, vms

_CERT = Path(__file__).parent / "fixtures" / "helper-cert.pem"
_KEY = Path(__file__).parent / "fixtures" / "helper-key.pem"
_FP = hashlib.sha256(ssl.PEM_cert_to_DER_cert(_CERT.read_text())).hexdigest()


def _read_request(conn: socket.socket) -> bytes:
    buf = b""
    conn.settimeout(2.0)
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


@pytest.fixture
def raw_server(monkeypatch):
    """Tiny raw-socket TLS server on 127.0.0.1:0 with pluggable per-connection handler."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(_CERT), str(_KEY))
    stop = threading.Event()
    state = {"handler": lambda conn, stop: conn.close(), "requests": 0}

    def accept_loop():
        srv.settimeout(0.05)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            state["requests"] += 1
            h = state["handler"]

            def run(c=conn, fn=h):
                tls = None
                try:
                    tls = ctx.wrap_socket(c, server_side=True)
                    fn(tls, stop)
                except OSError:
                    pass
                finally:
                    for s in (tls, c):
                        if s is not None:
                            try:
                                s.close()
                            except OSError:
                                pass

            threading.Thread(target=run, daemon=True).start()

    t = threading.Thread(target=accept_loop, daemon=True)
    t.start()
    monkeypatch.setattr(guest, "PORT", port)
    monkeypatch.setattr(guest, "_connect", lambda vm: ("127.0.0.1", "tok", _FP))
    guest._conn.clear()
    try:
        yield port, state
    finally:
        stop.set()
        srv.close()
        t.join(timeout=1.0)
        guest._conn.clear()


@pytest.mark.parametrize(
    "head",
    [
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: 100\r\n\r\n",
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n",
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n",
    ],
)
def test_body_drip_times_out_within_deadline(raw_server, head):
    _, state = raw_server

    def drip(conn, stop):
        _read_request(conn)
        conn.sendall(head)
        for _ in range(100):
            if stop.is_set():
                return
            conn.sendall(b"{")
            stop.wait(0.2)

    state["handler"] = drip
    t0 = time.monotonic()
    with pytest.raises(guest.HelperError, match="did not answer"):
        guest.call("vm", "GET", "/info", timeout=0.5)
    assert time.monotonic() - t0 < 1.5
    assert "vm" not in guest._conn


@pytest.mark.parametrize(
    "chunks",
    [
        [],
        [b"H", b"T", b"T", b"P"],
        [b"HTTP/1.1 200"],
        [b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"],
    ],
)
def test_status_line_and_header_drip_time_out_within_deadline(raw_server, chunks):
    _, state = raw_server

    def drip(conn, stop):
        _read_request(conn)
        for ch in chunks:
            if stop.is_set():
                return
            conn.sendall(ch)
            stop.wait(0.2)
        stop.wait(3.0)

    state["handler"] = drip
    t0 = time.monotonic()
    with pytest.raises(guest.HelperError, match="did not answer"):
        guest.call("vm", "GET", "/info", timeout=0.5)
    assert time.monotonic() - t0 < 1.5
    assert "vm" not in guest._conn


def test_oversized_content_length_rejected_without_reading_body(raw_server):
    _, state = raw_server

    def large_header(conn, stop):
        _read_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 70000000\r\n\r\n")
        stop.wait(2.0)

    state["handler"] = large_header
    t0 = time.monotonic()
    with pytest.raises(guest.HelperError, match="too large"):
        guest.call("vm", "GET", "/screenshot", timeout=5.0)
    assert time.monotonic() - t0 < 1.0


def test_streamed_chunked_reply_over_cap_rejected(raw_server, monkeypatch):
    _, state = raw_server
    monkeypatch.setattr(guest, "MAX_REPLY", 1024)

    def chunked_big(conn, stop):
        _read_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/octet-stream\r\n\r\n")
        conn.sendall(b"800\r\n" + b"x" * 2048 + b"\r\n0\r\n\r\n")

    state["handler"] = chunked_big
    with pytest.raises(guest.HelperError, match="too large"):
        guest.call("vm", "GET", "/screenshot", timeout=2.0)


def test_redirect_302_is_rejected_and_not_followed(raw_server):
    _, state = raw_server
    second = socket.socket()
    second.bind(("127.0.0.1", 0))
    second.listen(2)
    second_port = second.getsockname()[1]
    second_hits = []
    stop2 = threading.Event()

    def watch_second():
        second.settimeout(0.05)
        while not stop2.is_set():
            try:
                c, _ = second.accept()
                second_hits.append(1)
                c.close()
            except TimeoutError:
                continue
            except OSError:
                break

    t2 = threading.Thread(target=watch_second, daemon=True)
    t2.start()

    def redirect(conn, stop):
        _read_request(conn)
        resp = f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{second_port}/steal\r\nContent-Length: 0\r\n\r\n"
        conn.sendall(resp.encode())

    state["handler"] = redirect
    try:
        with pytest.raises(guest.HelperError) as exc:
            guest.call("vm", "GET", "/info", timeout=2.0)
        assert exc.value.code == 302
        time.sleep(0.05)
        assert second_hits == []
    finally:
        stop2.set()
        second.close()
        t2.join(timeout=1.0)


def test_proxy_env_is_ignored(raw_server, monkeypatch):
    _, state = raw_server
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:1")

    def ok(conn, stop):
        _read_request(conn)
        body = b'{"ok":true}'
        conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

    state["handler"] = ok
    assert guest.call("vm", "GET", "/info", timeout=2.0) == {"ok": True}


@pytest.mark.parametrize(
    "body",
    [
        b"X" * (1 << 20),
        b'{"error":"' + b"X" * (1 << 20) + b'"}',
        json.dumps({"error": "E" * 5000, "extra": "Y" * 5000}).encode(),
    ],
)
def test_500_with_large_body_caps_error_message(raw_server, body):
    _, state = raw_server

    def err_500(conn, stop):
        _read_request(conn)
        conn.sendall(f"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode())
        conn.sendall(body)

    state["handler"] = err_500
    with pytest.raises(guest.HelperError) as exc:
        guest.call("vm", "GET", "/info", timeout=2.0)
    assert exc.value.code == 500
    assert len(str(exc.value)) <= 2100


def test_normal_json_and_png_responses(raw_server):
    _, state = raw_server

    def dispatch(conn, stop):
        req = _read_request(conn)
        if b"GET /screenshot" in req:
            png = b"\x89PNG\r\n\x1a\nDATA"
            conn.sendall(
                f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nX-Scale: 0.5\r\nContent-Length: {len(png)}\r\n\r\n".encode() + png
            )
        else:
            body = b'{"version":"1.0"}'
            conn.sendall(
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
            )

    state["handler"] = dispatch
    info, headers = guest.call_with_headers("vm", "GET", "/info", timeout=2.0)
    assert info == {"version": "1.0"} and headers["Content-Type"].startswith("application/json")
    raw, shot_headers = guest.call_with_headers("vm", "GET", "/screenshot", timeout=2.0)
    assert raw == b"\x89PNG\r\n\x1a\nDATA" and shot_headers["X-Scale"] == "0.5"


def test_invalid_json_200_and_cutoff_raise_helper_error(raw_server):
    _, state = raw_server

    def bad_json(conn, stop):
        _read_request(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 4\r\n\r\n{bad")

    state["handler"] = bad_json
    with pytest.raises(guest.HelperError, match="invalid JSON"):
        guest.call("vm", "GET", "/info", timeout=2.0)

    def cutoff(conn, stop):
        _read_request(conn)
        conn.close()

    state["handler"] = cutoff
    with pytest.raises(guest.HelperError, match="cut off"):
        guest.call("vm", "GET", "/info", timeout=2.0)


def test_forget_and_lifecycle_clear_resolved_vm_id(monkeypatch):
    guest._conn.clear()
    guest._conn["uuid-1"] = ("10.0.0.5", "tok1", "fp1")
    guest._conn["uuid-2"] = ("10.0.0.6", "tok2", "fp2")
    guest.forget("uuid-1")
    guest.forget("missing")
    assert "uuid-1" not in guest._conn and "uuid-2" in guest._conn

    guest._conn["uuid-1"] = ("10.0.0.5", "tok1", "fp1")
    guest._conn["my-vm"] = ("10.0.0.9", "other", "fp9")
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
    monkeypatch.setattr(guest, "is_windows", lambda vm: False)
    monkeypatch.setattr(vms, "execute", lambda vm, argv, timeout=60: utm.ExecResult(0, "", "", False))
    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-1", "my-vm", "stopped", "qemu"))
    backend = type("Backend", (), {
        "execute": staticmethod(lambda vm, argv, timeout=60: utm.ExecResult(0, "", "", False)),
        "start": staticmethod(lambda vm: None),
        "list_vms": staticmethod(lambda: [utm.Vm("uuid-1", "my-vm", "stopped", "qemu")]),
    })()
    monkeypatch.setattr(vms, "backend_of", lambda vm: backend)
    monkeypatch.setattr(vms, "start", lambda vm: None)

    async def ready(vm, timeout=300):
        return {"ready": True}

    monkeypatch.setattr(ops, "vm_ready", ready)
    asyncio.run(ops.vm_reboot("my-vm"))
    assert "uuid-1" not in guest._conn
    assert "my-vm" in guest._conn

    monkeypatch.setattr(vms, "find", lambda vm: utm.Vm("uuid-2", "box", "started", "qemu"))
    monkeypatch.setattr(vms, "stop", lambda vm, method="request": None)
    monkeypatch.setattr(vms, "snapshots", lambda vm, action, name="": "")

    guest._conn["uuid-2"] = ("10.0.0.6", "tok2", "fp2")
    asyncio.run(server.vm_start("box", wait_for_agent=False))
    assert "uuid-2" not in guest._conn

    guest._conn["uuid-2"] = ("10.0.0.6", "tok2", "fp2")
    asyncio.run(server.vm_stop("box"))
    assert "uuid-2" not in guest._conn

    guest._conn["uuid-2"] = ("10.0.0.6", "tok2", "fp2")
    asyncio.run(server.vm_snapshot("box", "list"))
    assert "uuid-2" in guest._conn

    asyncio.run(server.vm_snapshot("box", "restore", "snap1"))
    assert "uuid-2" not in guest._conn
    guest._conn.clear()


def _fake_https_conn(cert_der: bytes, *, on_connect=None, on_request=None, on_getresponse=None, reply: bytes = b'{"ok":true}'):
    class FakeSock:
        def getpeercert(self, binary_form=False):
            return cert_der

        def shutdown(self, how):
            pass

    class FakeMsg:
        def get_content_type(self):
            return "application/json"

    class FakeResp:
        status = 200
        reason = "OK"
        msg = FakeMsg()
        length = 0

        def getheader(self, name):
            return str(len(reply)) if name == "Content-Length" else None

        def read(self, amt):
            return reply

        def getheaders(self):
            return [("Content-Type", "application/json")]

        def close(self):
            pass

    class FakeConn:
        def __init__(self, host, port, timeout=None, context=None):
            self.sock = None

        def connect(self):
            if on_connect:
                on_connect()
            self.sock = FakeSock()

        def request(self, method, url, body=None, headers=None):
            if on_request:
                on_request(method, url)

        def getresponse(self):
            if on_getresponse:
                on_getresponse()
            return FakeResp()

        def close(self):
            pass

    return FakeConn


@pytest.mark.parametrize("fail_at", ["request", "getresponse"])
def test_post_does_not_retry_after_send_oserror_while_get_and_put_do(monkeypatch, fail_at):
    cert_der = ssl.PEM_cert_to_DER_cert(_CERT.read_text())
    state = {"connects": 0, "requests": [], "fail_calls": 0, "max_fails": 1}
    monkeypatch.setattr(guest, "_connect", lambda vm: state.__setitem__("connects", state["connects"] + 1) or ("10.0.0.5", "tok1", _FP))

    def on_request(method, url):
        state["requests"].append((method, url))
        if fail_at == "request" and state["fail_calls"] < state["max_fails"]:
            state["fail_calls"] += 1
            raise ConnectionResetError("connection reset during send")

    def on_getresponse():
        if fail_at == "getresponse" and state["fail_calls"] < state["max_fails"]:
            state["fail_calls"] += 1
            raise ConnectionResetError("connection reset reading reply")

    monkeypatch.setattr(http.client, "HTTPSConnection", _fake_https_conn(cert_der, on_request=on_request, on_getresponse=on_getresponse))
    guest._conn.clear()
    try:
        # POST must fail immediately without retrying once conn.request was reached.
        state["max_fails"] = 2
        with pytest.raises(guest.HelperError, match="cannot reach the helper"):
            guest.call("vm", "POST", "/run", {"argv": ["id"]}, timeout=2.0)
        assert state["requests"] == [("POST", "/run")]
        assert state["connects"] == 1
        assert "vm" not in guest._conn

        # Idempotent GET and PUT still retry once on attempt 0.
        for method, path, body in (("GET", "/info", None), ("PUT", "/clipboard", {"text": "hi"})):
            state.update(connects=0, requests=[], fail_calls=0, max_fails=1)
            guest._conn.clear()
            assert guest.call("vm", method, path, body, timeout=2.0) == {"ok": True}
            assert state["requests"] == [(method, path), (method, path)]
            assert state["connects"] == 2
    finally:
        guest._conn.clear()


def test_post_retries_once_on_pre_send_connect_oserror(monkeypatch):
    cert_der = ssl.PEM_cert_to_DER_cert(_CERT.read_text())
    state = {"connect_calls": 0, "requests": []}
    monkeypatch.setattr(guest, "_connect", lambda vm: ("10.0.0.5", "tok1", _FP))

    def on_connect():
        state["connect_calls"] += 1
        if state["connect_calls"] == 1:
            raise ConnectionRefusedError("not listening yet")

    monkeypatch.setattr(
        http.client,
        "HTTPSConnection",
        _fake_https_conn(
            cert_der,
            on_connect=on_connect,
            on_request=lambda m, u: state["requests"].append((m, u)),
            reply=b'{"pid":42}',
        ),
    )
    guest._conn.clear()
    try:
        assert guest.call("vm", "POST", "/run", {"argv": ["id"]}, timeout=2.0) == {"pid": 42}
        assert state["connect_calls"] == 2
        assert state["requests"] == [("POST", "/run")]
    finally:
        guest._conn.clear()


def test_post_keeps_401_and_pin_mismatch_retries(raw_server, monkeypatch):
    _, state = raw_server
    seen = []

    def dispatch(conn, stop):
        req = _read_request(conn)
        if not req:
            return
        head, _, rest = req.partition(b"\r\n\r\n")
        cl = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                cl = int(line.split(b":", 1)[1].strip())
        while len(rest) < cl:
            chunk = conn.recv(4096)
            if not chunk:
                break
            rest += chunk
        seen.append(head)
        if b"Bearer tok-new" not in head:
            body = b'{"error":"unauthorized"}'
            conn.sendall(f"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        else:
            body = b'{"pid":7}'
            conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

    state["handler"] = dispatch
    conns = iter([("127.0.0.1", "tok-old", _FP), ("127.0.0.1", "tok-new", _FP)])
    monkeypatch.setattr(guest, "_connect", lambda vm: next(conns))
    guest._conn.clear()
    assert guest.call("vm", "POST", "/run", {"argv": ["id"]}, timeout=2.0) == {"pid": 7}
    assert len(seen) == 2

    seen.clear()
    conns = iter([("127.0.0.1", "tok-new", "0" * 64), ("127.0.0.1", "tok-new", _FP)])
    guest._conn.clear()
    assert guest.call("vm", "POST", "/run", {"argv": ["id"]}, timeout=2.0) == {"pid": 7}
    assert len(seen) == 1
