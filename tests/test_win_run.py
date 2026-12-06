"""Unit tests for scripts/win_run.py and scripts/serve_once.py (no ssh or VM)."""

import asyncio
import base64
from contextlib import contextmanager
import http.client
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_win_run():
    spec = importlib.util.spec_from_file_location("win_run", ROOT / "scripts" / "win_run.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"exit_code": 0}, 0),
        ({"exit_code": 3}, 3),
        ({"exit_code": -1}, -1),
        ({}, 1),
        ({"exit_code": None}, 1),
    ],
)
def test_job_exit_code(reply, expected):
    win_run = load_win_run()
    assert win_run.job_exit_code(reply) == expected


def test_follow_job_missing_exit_code_warns(monkeypatch, capsys):
    win_run = load_win_run()

    async def fake_start(vm, argv, as_="user", cwd=None, show=False):
        return {"id": "job-1", "pid": 42}

    async def fake_log(vm, job_id, offset=0, wait=0, max_bytes=65536):
        return {"running": False, "text": "out\n", "next_offset": 4}

    monkeypatch.setattr(win_run.ops, "vm_job_start", fake_start)
    monkeypatch.setattr(win_run.ops, "vm_job_log", fake_log)
    code = asyncio.run(win_run._follow_job("vm-1", ["cmd.exe"]))
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == "out\n"
    assert "job ended without an exit code" in captured.err


def test_serve_once_token_and_404(tmp_path):
    payload = tmp_path / "src.tar"
    data = b"tar-payload-\x00\x01\x02" * 64
    payload.write_bytes(data)
    port = _free_port()
    token = "secret-token-value"
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "serve_once.py"), "127.0.0.1", str(port), token, str(payload)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline()
        assert ready.startswith("READY ")

        for bad_path in ("/", "/wrong-token"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", bad_path)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == 404

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", f"/{token}")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status == 200
        assert body == data

        assert proc.wait(timeout=5) == 0
        with pytest.raises(OSError):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            conn.request("GET", f"/{token}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_clean_uses_lock_and_path_guard(monkeypatch):
    win_run = load_win_run()
    events = []
    started = []

    @contextmanager
    def fake_lock(host):
        events.append(("lock_enter", host))
        try:
            yield
        finally:
            events.append(("lock_exit", host))

    async def fake_ready(vm, timeout=300):
        return {"ready": True}

    async def fake_job_start(vm, argv, as_="user", cwd=None, show=False):
        started.append((vm, argv, as_))
        return {"id": "j1", "pid": 99}

    async def fake_job_log(vm, job_id, offset=0, wait=30, max_bytes=65536):
        return {"running": False, "text": "", "next_offset": 0, "exit_code": 0}

    monkeypatch.setenv("RV_HOST", "testhost")
    monkeypatch.setenv("RV_NAME", "deskbox-win")
    monkeypatch.setattr(win_run, "vm_lock", fake_lock)
    monkeypatch.setattr(win_run.vms, "find", lambda name: type("V", (), {"id": "vm-id"})())
    monkeypatch.setattr(win_run.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(win_run.ops, "vm_ready", fake_ready)
    monkeypatch.setattr(win_run.ops, "vm_job_start", fake_job_start)
    monkeypatch.setattr(win_run.ops, "vm_job_log", fake_job_log)

    assert win_run.main(["clean", "7"]) == 0
    assert events == [("lock_enter", "testhost"), ("lock_exit", "testhost")]
    assert len(started) == 1
    vm, argv, as_ = started[0]
    assert vm == "vm-id"
    assert as_ == "user"
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    ps = base64.b64decode(argv[4]).decode("utf-16-le")
    assert "C:\\build" in ps
    assert "AddDays(-7)" in ps
    assert "StartsWith($rootFull" in ps

    with pytest.raises(SystemExit):
        win_run.main(["clean", "-1"])


@pytest.mark.skipif(sys.platform != "win32", reason="run.ps1 runs on Windows guests only")
def test_run_ps1_pester():
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                        f"Invoke-Pester -Path '{ROOT / 'scripts' / 'windows' / 'run.Tests.ps1'}' -EnableExit"],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
