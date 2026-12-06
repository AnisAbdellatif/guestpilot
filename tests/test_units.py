import io
import json
import shutil
import socket
import tempfile
import threading
import urllib.request
from pathlib import Path

import pytest

from guestpilot import guest, keys, qmp, transfer, utm
from helpers import short_tmpdir, unix_sockets


def test_combos_for_maps_case_symbols_and_whitespace():
    assert keys.combos_for("Hi! a_b\n") == ["shift-h", "i", "shift-1", "spc", "a", "shift-minus", "b", "ret"]
    with pytest.raises(ValueError):
        keys.combos_for("é")


def test_combos_follow_the_layout_including_dead_keys():
    assert keys.combos_for("zy@", "de") == ["y", "z", "alt_r-q"]
    assert keys.combos_for("aâ^", "fr") == ["q", "bracket_left", "q", "bracket_left", "spc"]
    with pytest.raises(ValueError, match="vm_paste"):
        keys.combos_for("✓", "de")


def test_parse_native_windows_and_linux_ids():
    assert guest.parse_native("hkl:4070409") == "de"  # en-US language, German keys
    assert guest.parse_native("hkl:f0010409") is None  # a layout variant we have no table for
    assert guest.parse_native("klid:0000040c") == "fr"
    assert guest.parse_native("   System Locale: LANG=de_CH\n       X11 Layout: ch\n      X11 Variant: fr") == "fr-ch"
    assert guest.parse_native('XKBMODEL="pc105"\nXKBLAYOUT="us"\nXKBVARIANT=""') == "en-us"
    assert guest.parse_native("") is None


def test_parse_exec_keeps_separators_order_and_empty_streams():
    out = utm.parse_exec(f"exited{utm.SEP}3{utm.SEP}hello\nworld{utm.SEP}")
    assert (out.exit_code, out.stdout, out.stderr, out.timed_out) == (3, "hello\nworld", "", False)
    running = utm.parse_exec(f"running{utm.SEP}42")
    assert running.timed_out and running.exit_code is None and "42" in running.stderr


def test_to_abs_covers_corners_and_rejects_outside():
    assert qmp.to_abs(0, 0, 1024, 768) == (0, 0)
    assert qmp.to_abs(1023, 767, 1024, 768) == (qmp.ABS_MAX, qmp.ABS_MAX)
    with pytest.raises(qmp.QmpError):
        qmp.to_abs(1024, 0, 1024, 768)


def test_png_size_reads_ihdr():
    header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1280).to_bytes(4, "big") + (800).to_bytes(4, "big")
    assert qmp.png_size(header) == (1280, 800)


def test_sock_path_is_stable_and_case_insensitive(monkeypatch):
    monkeypatch.setattr(qmp, "SOCK_DIR", Path("/tmp/utm-test"))
    assert qmp.sock_path("abc") == qmp.sock_path("ABC")
    assert qmp.sock_path("20D816EE-5E86-4907-8FE6-6B0014C9DBBB").name.startswith("q")


def fake_qmp(monkeypatch, replies, vm_id="vm"):
    """A one-connection unix-socket QMP server; returns the list of commands it received."""
    d = short_tmpdir()
    monkeypatch.setattr(qmp, "SOCK_DIR", Path(d))
    sock_file = qmp.sock_path(vm_id)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_file))
    srv.listen(1)
    seen = []

    def serve():
        try:
            conn, _ = srv.accept()
            with conn, conn.makefile("rw") as f:
                f.write(json.dumps({"QMP": {}}) + "\n")
                f.flush()
                for reply in replies:
                    seen.append(json.loads(f.readline()))
                    f.write(json.dumps({"event": "NOISE"}) + "\n" + json.dumps(reply) + "\n")
                    f.flush()
        finally:
            srv.close()
            shutil.rmtree(d, ignore_errors=True)

    threading.Thread(target=serve, daemon=True).start()
    return seen


@unix_sockets
def test_run_sends_capabilities_first_and_skips_events(monkeypatch, utm_qmp):
    seen = fake_qmp(monkeypatch, [{"return": {}}, {"return": {"UUID": "vm"}}, {"return": {}}, {"return": {"ok": 1}}])
    qmp.send_keys("vm", ["ctrl-alt-delete", "ret"])
    assert [m["execute"] for m in seen] == ["qmp_capabilities", "query-uuid", "send-key", "send-key"]
    assert [k["data"] for k in seen[2]["arguments"]["keys"]] == ["ctrl", "alt", "delete"]


@unix_sockets
def test_run_raises_qmp_errors(monkeypatch, utm_qmp):
    fake_qmp(monkeypatch, [{"return": {}}, {"return": {"UUID": "vm"}}, {"error": {"class": "GenericError", "desc": "nope"}}])
    with pytest.raises(qmp.QmpError, match="nope"):
        qmp.execute("vm", "screendump", {})


@unix_sockets
def test_unreachable_qmp_says_how_to_fix(monkeypatch, utm_qmp):
    d = short_tmpdir()
    try:
        monkeypatch.setattr(qmp, "SOCK_DIR", Path(d))
        with pytest.raises(qmp.QmpError, match="vm_enable_qmp"):
            qmp.execute("vm", "query-status")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_serve_once_download_and_upload(tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"x" * 300_000)

    def fetch(url):
        assert urllib.request.urlopen(url).read() == src.read_bytes()
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(url.rsplit("/", 1)[0] + "/wrong")

    transfer.serve_once("127.0.0.1", src, False, fetch)

    dst = tmp_path / "dst.bin"
    put = lambda url: urllib.request.urlopen(urllib.request.Request(url, data=b"payload", method="PUT"))
    res = transfer.serve_once("127.0.0.1", dst, True, put)
    assert not dst.exists()
    assert res.claimed and res.complete and res.part is not None
    assert res.part.read_bytes() == b"payload"
    res.part.unlink()


def test_curl_argv_picks_windows_curl_by_path():
    assert transfer.curl_argv(r"C:\t\a.zip", False) == ["curl.exe", "-sSf", "-K", "-", "-o", r"C:\t\a.zip"]
    assert transfer.curl_argv("/tmp/a", True)[3:] == ["sh", "/tmp/a", "-T"]


def test_ppm_to_png_keeps_pixels_even_when_data_starts_with_whitespace():
    import zlib

    pixels = bytes([0x20, 0x0A, 0x0D, 1, 2, 3])  # 2x1; the first bytes are whitespace
    png = qmp.ppm_to_png(b"P6\n2 1\n255\n" + pixels)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and qmp.png_size(png) == (2, 1)
    idat = png.index(b"IDAT")
    n = int.from_bytes(png[idat - 4 : idat], "big")
    assert zlib.decompress(png[idat + 4 : idat + 4 + n]) == b"\x00" + pixels


def test_ppm_to_png_rejects_garbage():
    for bad in (b"\x89PNG....", b"P6\n2 1\n65535\n" + bytes(12), b"P6\n2 1\n255\nxx"):
        with pytest.raises(qmp.QmpError):
            qmp.ppm_to_png(bad)


def test_screenshot_asks_for_ppm_and_returns_png(monkeypatch, tmp_path, utm_qmp):
    seen = {}

    def socket_run(vm_id, commands, timeout=15):
        seen.update(commands[0][1])
        open(commands[0][1]["filename"], "wb").write(b"P6\n1 1\n255\n\x01\x02\x03")

    monkeypatch.setattr(qmp, "EXCHANGE", tmp_path)
    monkeypatch.setattr(qmp, "_socket_run", socket_run)
    assert qmp.png_size(qmp.screenshot("vm")) == (1, 1) and seen["format"] == "ppm"
    assert list(tmp_path.iterdir()) == []


def test_send_keys_waits_for_the_guest_to_drain_the_queue(monkeypatch):
    slept = []
    monkeypatch.setattr(qmp, "run", lambda *a: None)
    monkeypatch.setattr(qmp.time, "sleep", slept.append)
    qmp.send_keys("vm", ["a"] * 100)
    assert slept[0] >= 100 * qmp.DRAIN_PER_COMBO - 0.5


def test_read_reply_rejects_malformed_or_oversized_lines():
    for bad in (
        "",
        "not json\n",
        "[]\n",
        "123\n",
        '"str"\n',
        "null\n",
        '{"error": "boom"}\n',
        '{"error": null}\n',
        '{"error": 42}\n',
        '{"error": []}\n',
        '{"return": {}}',
        '{"return": "' + "a" * (1 << 20) + '"}\n',
    ):
        with pytest.raises(qmp.QmpError):
            qmp._read_reply(io.StringIO(bad))

    with pytest.raises(qmp.QmpError, match="too large"):
        qmp._read_reply(io.StringIO("x" * ((1 << 20) + 1) + "\n"))

    with pytest.raises(qmp.QmpError, match="GenericError: boom"):
        qmp._read_reply(io.StringIO('{"error": {"class": "GenericError", "desc": "boom"}}\n'))

    exact_limit = '{"return": "' + "a" * ((1 << 20) - len('{"return": ""}\n')) + '"}\n'
    assert len(exact_limit) == (1 << 20)
    assert qmp._read_reply(io.StringIO('{"event": "NOISE"}\n' + exact_limit)) == "a" * (
        (1 << 20) - len('{"return": ""}\n')
    )

def test_env_prefers_the_new_name_and_falls_back_to_the_old(monkeypatch):
    from guestpilot import vms
    monkeypatch.delenv("GUESTPILOT_SSH_USER", raising=False)
    monkeypatch.setenv("UTM_MCP_SSH_USER", "old")
    assert vms.env("SSH_USER") == "old"
    monkeypatch.setenv("GUESTPILOT_SSH_USER", "new")
    assert vms.env("SSH_USER") == "new"
