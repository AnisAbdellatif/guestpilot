import base64
import json
import subprocess

import pytest

from guestpilot import libvirt, tunnel, vms
from guestpilot.libvirt import LibvirtBackend
from guestpilot.vms import Vm, VmError
from helpers import assert_private

VM = Vm("uuid-1", "web", "started", "libvirt", "asus-tuf")


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def backend(replies=(), uri="qemu+ssh://asus-tuf/system"):
    """A backend whose virsh runner returns canned outputs (callables are called) and records calls."""
    b = LibvirtBackend(uri)
    b.calls = []
    queue = list(replies)

    def virsh(*args, input=None, timeout=60):
        b.calls.append((args, input))
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r(*args, input=input) if callable(r) else r

    b._virsh = virsh
    return b


def agent(ret):
    return json.dumps({"return": ret}) + "\n"


def test_list_vms_maps_states_and_labels_the_host():
    b = backend(["web\nold db\n\n", "Name: web\nUUID: u1\nState: running\nName: old db\nUUID: u2\nState: shut off\n"])
    got = b.list_vms()
    assert [(v.id, v.name, v.status, v.backend, v.host) for v in got] == [
        ("u1", "web", "started", "libvirt", "asus-tuf"), ("u2", "old db", "stopped", "libvirt", "asus-tuf")]
    assert len(b.calls) == 2


def test_list_vms_batches_dominfo_across_domains():
    names = "web\nold db\nwin 11\n\n"
    dominfo = (
        "virsh # \r<dominfo 'web'\n"
        "Id:             1\n"
        "Name:           web\n"
        "UUID:           u1\n"
        "State:          running\n\n"
        "virsh # \r<dominfo 'old db'\n"
        "Id:             -\n"
        "Name:           old db\n"
        "UUID:           u2\n"
        "State:          shut off\n\n"
        "virsh # \r<dominfo 'win 11'\n"
        "Id:             4\n"
        "Name:           win 11\n"
        "UUID:           u3\n"
        "State:          paused\n\n"
        "virsh # \n"
    )
    b = backend([names, dominfo])
    got = b.list_vms()
    assert [(v.id, v.name, v.status, v.backend, v.host) for v in got] == [
        ("u1", "web", "started", "libvirt", "asus-tuf"),
        ("u2", "old db", "stopped", "libvirt", "asus-tuf"),
        ("u3", "win 11", "paused", "libvirt", "asus-tuf"),
    ]
    assert b.calls == [
        (("list", "--all", "--name"), None),
        ((), "dominfo 'web'\ndominfo 'old db'\ndominfo 'win 11'\n"),
    ]


def test_list_vms_empty_and_odd_names_are_asked_one_by_one():
    b_empty = backend(["\n"])
    assert b_empty.list_vms() == [] and len(b_empty.calls) == 1

    # a quote or control character cannot go through virsh's stdin parser: that domain is asked by argv, the rest still batched
    b = backend(["web\nit's\n", "Name: it's\nUUID: u2\nState: running\n", "Name: web\nUUID: u1\nState: shut off\n"])
    got = b.list_vms()
    assert [(v.id, v.name, v.status) for v in got] == [("u1", "web", "stopped"), ("u2", "it's", "started")]
    assert b.calls == [(("list", "--all", "--name"), None), (("dominfo", "it's"), None), ((), "dominfo 'web'\n")]


def test_ips_keeps_routable_addresses_only():
    out = """ lo         00:00:00:00:00:00    ipv4         127.0.0.1/8
 -          -                    ipv6         ::1/128
 enp1s0     52:54:00:aa:bb:cc    ipv4         192.168.122.5/24
 -          -                    ipv6         fe80::5054:ff:feaa:bbcc/64
 -          -                    ipv6         fd00::5/64
"""
    assert backend([out]).ips(VM) == ["192.168.122.5", "fd00::5"]


@pytest.mark.parametrize("method,argv", [("request", ["shutdown", "uuid-1"]), ("force", ["destroy", "uuid-1", "--graceful"]), ("kill", ["destroy", "uuid-1"])])
def test_stop_maps_the_method(method, argv):
    b = backend([""])
    b.stop(VM, method)
    assert b.calls == [(tuple(argv), None)]


def test_stop_rejects_other_methods():
    with pytest.raises(VmError):
        backend().stop(VM, "nope")


def test_snapshots_argv_and_validation():
    b = backend(["a\nb\n", "", "", ""])
    assert b.snapshots(VM, "list", "") == "a\nb"
    b.snapshots(VM, "create", "s1"), b.snapshots(VM, "restore", "s1"), b.snapshots(VM, "delete", "s1")
    assert [c[0] for c in b.calls] == [("snapshot-list", "uuid-1", "--name"), ("snapshot-create-as", "uuid-1", "s1"),
                                       ("snapshot-revert", "uuid-1", "s1"), ("snapshot-delete", "uuid-1", "s1")]
    with pytest.raises(VmError, match="needs a snapshot name"):
        b.snapshots(VM, "create", "")


@pytest.mark.parametrize("action", ["create", "restore", "delete"])
@pytest.mark.parametrize("bad", ["-f", "--help", "s1\ns2", "s1\rs2", "s1\x00s2", "s1\x1b[31m", "s1\x7f"])
def test_snapshots_reject_leading_dash_and_control_characters(action, bad):
    b = backend([])
    with pytest.raises(VmError):
        b.snapshots(VM, action, bad)
    assert b.calls == []


def sent(call):
    return json.loads(call[0][2])


def test_execute_polls_until_exited_and_decodes(monkeypatch):
    slept = []
    monkeypatch.setattr(libvirt.time, "sleep", slept.append)
    b = backend([agent({"pid": 7}), agent({"exited": False}), agent({"exited": False}),
                 agent({"exited": True, "exitcode": 3, "out-data": b64("héllo".encode()), "err-data": b64(b"\xff")})])
    r = b.execute(VM, ["echo", "hi"], 30)
    assert (r.exit_code, r.stdout, r.stderr, r.timed_out) == (3, "héllo", "�", False)
    assert sent(b.calls[0]) == {"execute": "guest-exec", "arguments": {"path": "echo", "arg": ["hi"], "capture-output": True}}
    assert sent(b.calls[1])["arguments"] == {"pid": 7}
    assert slept == [0.1, 0.2]


def test_execute_timeout_reports_the_pid(monkeypatch):
    clock = iter([0, 1, 100])
    monkeypatch.setattr(libvirt.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(libvirt.time, "sleep", lambda s: None)
    b = backend([agent({"pid": 9}), agent({"exited": False}), agent({"exited": False})])
    r = b.execute(VM, ["sleep", "99"], 5)
    assert r.timed_out and r.exit_code is None and r.stderr == "still running after the timeout (guest pid 9)"
    assert r.stderr == vms.ExecResult(None, "", "still running after the timeout (guest pid 9)", True).stderr


def test_qmp_runs_each_command_and_returns_the_last():
    b = backend([agent({}), agent({"status": "running"})])
    assert b.qmp(VM, [("a", {}), ("query-status", {})]) == {"status": "running"}
    assert sent(b.calls[1]) == {"execute": "query-status", "arguments": {}}


def test_qmp_error_raises():
    b = backend([json.dumps({"error": {"class": "GenericError", "desc": "nope"}})])
    with pytest.raises(VmError, match="nope"):
        b.qmp(VM, [("x", {})])


def test_screenshot_accepts_ppm_and_png_and_refuses_the_rest():
    def shot(data):
        return lambda *a, input=None: open(a[3], "wb").write(data) and ""

    assert backend([shot(b"P6\n1 1\n255\nabc")]).screenshot_ppm(VM).startswith(b"P6")
    assert backend([shot(b"\x89PNG\r\n\x1a\nxx")]).screenshot_ppm(VM).startswith(b"\x89PNG")
    with pytest.raises(VmError, match="neither PPM nor PNG"):
        backend([shot(b"JUNK")]).screenshot_ppm(VM)


def test_push_batches_chunks_on_stdin_and_closes(tmp_path):
    src = tmp_path / "f"
    src.write_bytes(b"x" * (libvirt.CHUNK * 3 + 5))
    writes = lambda *a, input=None: "".join(agent({"count": l.count("buf") and len(base64.b64decode(json.loads(l.split("'")[1])["arguments"]["buf-b64"]))}) for l in input.splitlines())
    b = backend([agent(1000), writes, agent({})])
    assert b.transfer(VM, src, "/tmp/f", upload=False) == src.stat().st_size
    (_, batch), close = b.calls[1], b.calls[2]
    lines = batch.splitlines()
    assert len(lines) == 4 and all(l.startswith("qemu-agent-command uuid-1 '") for l in lines)
    assert all(len(json.loads(l.split("'")[1])["arguments"]["buf-b64"]) <= 64 * 1024 for l in lines)
    assert sent(close)["execute"] == "guest-file-close" and sent(b.calls[0])["arguments"]["mode"] == "wb"


def test_push_closes_the_handle_when_a_write_fails(tmp_path):
    src = tmp_path / "f"
    src.write_bytes(b"abc")
    b = backend([agent(5), VmError("disk full"), agent({})])
    with pytest.raises(VmError, match="disk full"):
        b.transfer(VM, src, "/x", upload=False)
    assert sent(b.calls[2])["execute"] == "guest-file-close"


def test_pull_reads_until_eof(tmp_path):
    chunk = lambda data, eof: agent({"count": len(data), "buf-b64": b64(data), "eof": eof})
    # one reply per read asked for: the second carries eof, the rest are past the end
    b = backend([agent(4), lambda *a, input=None: (chunk(b"ab", False) + chunk(b"cd", True) + chunk(b"", True) * (libvirt.BATCH - 2)), agent({})])
    out = tmp_path / "out"
    assert b.transfer(VM, out, "/g", upload=True) == 4
    assert out.read_bytes() == b"abcd"
    assert len(b.calls[1][1].splitlines()) == libvirt.BATCH and sent(b.calls[2])["execute"] == "guest-file-close"


@pytest.mark.parametrize("status,command", [("paused", "resume"), ("stopped", "start"), ("started", "start")])
def test_start_uses_uuid_and_resumes_paused_domains(status, command):
    b = backend([""])
    b.start(Vm("uuid-1", "not the uuid", status, "libvirt", "asus-tuf"))
    assert b.calls == [((command, "uuid-1"), None)]


@pytest.mark.parametrize("out,err,streams", [(True, False, "stdout"), (False, True, "stderr"), (True, True, "stdout and stderr")])
def test_execute_reports_truncation_without_retry(out, err, streams):
    b = backend([agent({"pid": 7}), agent({"exited": True, "exitcode": 0, "out-truncated": out, "err-truncated": err})])
    with pytest.raises(VmError, match=f"already ran, but {streams} was truncated; do not retry"):
        b.execute(VM, ["command"], 30)
    assert len(b.calls) == 2


@pytest.mark.parametrize("flags", [{}, {"out-truncated": False, "err-truncated": False}])
def test_execute_untruncated_signal_result_unchanged(flags):
    b = backend([agent({"pid": 7}), agent({"exited": True, "signal": 9, "out-data": b64(b"ok"), **flags})])
    assert b.execute(VM, ["command"], 30) == vms.ExecResult(-9, "ok", "", False)


def pull_batch(data=b"new", eof=True):
    return agent({"count": len(data), "buf-b64": b64(data), "eof": eof}) * libvirt.BATCH


@pytest.mark.parametrize("data", [b"", b"new"])
def test_pull_atomically_replaces_existing_file(tmp_path, data):
    out = tmp_path / "out"
    out.write_bytes(b"original")

    def close(*args, input=None):
        temp, = (p for p in tmp_path.iterdir() if p != out)
        assert_private(temp)
        assert out.read_bytes() == b"original"
        return agent({})

    batch = agent({"count": len(data), "buf-b64": b64(data), "eof": True})
    batch += agent({"count": 0, "buf-b64": "", "eof": True}) * (libvirt.BATCH - 1)
    b = backend([agent(4), batch, close])
    assert b.transfer(VM, out, "/g", upload=True) == len(data)
    assert out.read_bytes() == data
    assert list(tmp_path.iterdir()) == [out]


@pytest.mark.parametrize("failure", ["batch", "guest-close", "count", "decode", "rename", "temp", "local-close", "flush"])
def test_failed_pull_preserves_destination_and_cleans_temp(tmp_path, monkeypatch, failure):
    out = tmp_path / "out"
    out.write_bytes(b"original")
    replies = [agent(4), pull_batch(b"partial", eof=False)]
    if failure == "batch":
        replies += [VmError("middle batch failed"), agent({})]
    elif failure == "count":
        replies += [agent({"count": 99, "buf-b64": b64(b"bad"), "eof": True}) * libvirt.BATCH, agent({})]
    elif failure == "decode":
        replies += [agent({"count": 0, "buf-b64": "!", "eof": True}) * libvirt.BATCH, agent({})]
    else:
        replies += [pull_batch(), VmError("close failed") if failure == "guest-close" else agent({})]
    if failure == "rename":
        monkeypatch.setattr(libvirt.Path, "replace", lambda *a: (_ for _ in ()).throw(OSError("rename failed")))
    if failure == "temp":
        replies = [agent(4), agent({})]
        monkeypatch.setattr(libvirt.tempfile, "NamedTemporaryFile", lambda **k: (_ for _ in ()).throw(OSError("temp failed")))
    if failure in ("local-close", "flush"):
        factory = libvirt.tempfile.NamedTemporaryFile

        class FailingFile:
            def __init__(self, **kwargs):
                self.file = factory(**kwargs)
                self.name = self.file.name

            def __enter__(self):
                return self

            def write(self, data):
                return self.file.write(data)

            def __exit__(self, *args):
                try:
                    if failure == "flush":
                        raise OSError("flush failed")
                finally:
                    self.file.close()
                raise OSError("local close failed")

        monkeypatch.setattr(libvirt.tempfile, "NamedTemporaryFile", FailingFile)
    b = backend(replies)
    with pytest.raises((VmError, OSError, ValueError)):
        b.transfer(VM, out, "/g", upload=True)
    assert out.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [out]
    assert sent(b.calls[-1]) == {"execute": "guest-file-close", "arguments": {"handle": 4}}


def test_pull_checks_replies_after_eof_in_the_batch(tmp_path):
    out = tmp_path / "out"
    out.write_bytes(b"original")
    good = agent({"count": 0, "buf-b64": "", "eof": True})
    bad = agent({"count": 1, "buf-b64": "", "eof": True})
    b = backend([agent(4), good + bad + good * (libvirt.BATCH - 2), agent({})])
    with pytest.raises(VmError, match="returned 0 of 1"):
        b.transfer(VM, out, "/g", upload=True)
    assert out.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [out]


def test_endpoint_local_is_direct_and_ssh_goes_through_the_tunnel(monkeypatch):
    assert LibvirtBackend("qemu:///system").endpoint(VM, "10.0.0.5", 47123) == ("10.0.0.5", 47123)
    assert LibvirtBackend("qemu:///system").label == "local"
    seen = []
    monkeypatch.setattr(tunnel, "forward", lambda *a: seen.append(a) or 5555)
    b = LibvirtBackend("qemu+ssh://root@box.example:2222/system")
    assert b.label == "box.example"
    assert b.endpoint(VM, "192.168.122.5", 47123) == ("127.0.0.1", 5555)
    assert seen == [("root@box.example", 2222, "192.168.122.5", 47123)]
    LibvirtBackend("qemu+ssh://box/system").endpoint(VM, "1.2.3.4", 1)
    assert seen[1] == ("box", None, "1.2.3.4", 1)
    with pytest.raises(VmError, match="qemu\\+ssh"):
        LibvirtBackend("qemu+tcp://box/system").endpoint(VM, "1.2.3.4", 1)


def test_virsh_failure_carries_stderr(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "error: domain not found\n"))
    with pytest.raises(VmError, match="domain not found"):
        LibvirtBackend("qemu:///system")._virsh("start", "x")


# --- dispatch across backends

class Fake:
    qmp_needs_setup = False
    is_closed = False

    def closed(self):
        return self.is_closed

    def __init__(self, label, *names):
        self.label, self.vms = label, [Vm(f"{label}-{n}", n, "started", "x", label) for n in names]

    def list_vms(self):
        self.is_closed = False  # like UTM: asking opens the app
        if isinstance(self.vms, Exception):
            raise self.vms
        return self.vms

    def start(self, vm):
        self.started = vm


@pytest.fixture
def two(monkeypatch):
    a, b = Fake("utm", "win", "dup"), Fake("srv", "web", "dup")
    monkeypatch.setattr(vms, "backends", lambda: [a, b])
    return a, b


def test_find_by_name_and_by_id(two):
    assert vms.find("web").host == "srv" and vms.find("utm-win").name == "win"


def test_find_ambiguous_lists_qualified_names(two):
    with pytest.raises(VmError, match=r"dup@utm, dup@srv"):
        vms.find("dup")


def test_find_with_label_selects_the_backend(two):
    assert vms.find("dup@srv").id == "srv-dup" and vms.find("dup@utm").id == "utm-dup"


def test_find_not_found_names_every_backend_searched(two):
    with pytest.raises(VmError, match=r"searched: utm, srv"):
        vms.find("ghost")


def test_find_survives_one_backend_being_down(two):
    two[1].vms = VmError("ssh: no route")
    assert vms.find("win").host == "utm"
    with pytest.raises(VmError, match="srv: ssh: no route"):
        vms.find("web")


def test_list_leaves_a_closed_app_closed_and_says_so(two):
    two[0].is_closed = True
    note, *rest = vms.list_vms()
    assert two[0].is_closed and [v.name for v in rest] == ["web", "dup"]
    assert (note.id, note.name, note.host) == ("", "", "utm") and "closed" in note.status


def test_list_includes_an_open_app(two):
    assert [v.name for v in vms.list_vms()] == ["win", "dup", "web", "dup"]


@pytest.mark.parametrize("ref", ["web", "srv-web", "dup", "web@srv"])
def test_find_leaves_a_closed_app_closed_when_another_host_has_the_vm(two, ref):
    two[0].is_closed = True
    assert vms.find(ref).host == "srv" and two[0].is_closed


@pytest.mark.parametrize("ref", ["win", "utm-win", "dup@utm"])
def test_find_opens_a_closed_app_when_the_vm_can_only_be_there(two, ref):
    two[0].is_closed = True
    assert vms.find(ref).host == "utm" and not two[0].is_closed


@pytest.mark.parametrize("reply,closed", [("true", False), ("false", True), (VmError("osascript timed out"), True)])
def test_utm_closed_asks_without_a_tell_block(monkeypatch, reply, closed):
    from guestpilot import utm

    def osa(script, *args, **kw):
        assert "tell" not in script  # a tell block would open UTM
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(utm, "osa", osa)
    assert utm.UtmBackend().closed() is closed


def test_module_functions_dispatch_to_the_owning_backend(two):
    vms.start("web")
    assert two[1].started.id == "srv-web" and not hasattr(two[0], "started")


# --- tunnel

class FakeProc:
    exits = False  # set on the class to model ssh dying at once

    def __init__(self, cmd, **k):
        self.cmd, self.alive, self.returncode = cmd, not FakeProc.exits, 255 if FakeProc.exits else None
        self.stderr = type("E", (), {"read": lambda s: "Permission denied"})()
        procs.append(self)

    def poll(self):
        return None if self.alive else (self.returncode or 255)

    def terminate(self):
        self.alive = False

    kill = terminate

    def wait(self, timeout=None):
        pass


procs: list[FakeProc] = []


@pytest.fixture
def fake_ssh(monkeypatch):
    procs.clear()
    tunnel._forwards.clear()
    FakeProc.exits = False
    ports, dead = iter(range(6000, 6100)), set()
    monkeypatch.setattr(tunnel, "_free_port", lambda: next(ports))
    monkeypatch.setattr(tunnel, "_accepts", lambda p: p not in dead)
    monkeypatch.setattr(tunnel.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(tunnel.time, "sleep", lambda s: None)
    yield dead
    FakeProc.exits = False
    tunnel._forwards.clear()


def test_forward_command_and_cache_reuse(fake_ssh):
    p = tunnel.forward("root@h", 2222, "10.0.0.5", 47123)
    assert p == 6000 and tunnel.forward("root@h", 2222, "10.0.0.5", 47123) == 6000 and len(procs) == 1
    cmd = procs[0].cmd
    assert cmd[:2] == ["ssh", "-N"] and "ExitOnForwardFailure=yes" in cmd and "BatchMode=yes" in cmd
    assert "127.0.0.1:6000:10.0.0.5:47123" in cmd and cmd[-3:] == ["-p", "2222", "root@h"]


def test_forward_restarts_a_dead_process_and_a_new_ip_gets_its_own(fake_ssh):
    tunnel.forward("h", None, "10.0.0.5", 1)
    procs[0].alive = False
    assert tunnel.forward("h", None, "10.0.0.5", 1) == 6001 and len(procs) == 2
    assert tunnel.forward("h", None, "10.0.0.9", 1) == 6002 and procs[1].alive


def test_forward_restarts_when_the_port_stops_accepting(fake_ssh):
    tunnel.forward("h", None, "10.0.0.5", 1)
    fake_ssh.add(6000)
    assert tunnel.forward("h", None, "10.0.0.5", 1) == 6001 and not procs[0].alive


def test_forward_reports_ssh_stderr_when_it_exits(fake_ssh):
    FakeProc.exits = True
    fake_ssh.add(6000)
    with pytest.raises(VmError, match="Permission denied"):
        tunnel.forward("h", None, "10.0.0.5", 1)


def test_peer_ip_remote_asks_the_host_for_its_route(monkeypatch):
    seen = []

    def fake(target, port, argv, timeout=20):
        seen.append((target, port, argv))
        return "192.168.122.50 dev virbr0 src 192.168.122.1 uid 1000\n    cache\n"

    monkeypatch.setattr(libvirt.tunnel, "ssh_run", fake)
    b = libvirt.LibvirtBackend("qemu+ssh://me@asus-tuf:2222/system")
    assert b.peer_ip(None, "192.168.122.50") == "192.168.122.1"
    assert seen == [("me@asus-tuf", 2222, ["ip", "-4", "route", "get", "192.168.122.50"])]


def test_batch_ignores_the_prompt_virsh_echoes_for_stdin_commands():
    # real virsh echoes "virsh # <command>" before each reply even without a tty (seen on asus-tuf)
    echoed = lambda *a, input=None: "".join(f"virsh # \r<{l}\n" + agent({"n": i}) for i, l in enumerate(input.splitlines())) + "virsh # \n"
    assert backend([echoed])._batch(["qemu-agent-command u '{}'"] * 3) == [{"n": 0}, {"n": 1}, {"n": 2}]


@pytest.mark.parametrize("uris,platform,label,connections", [
    ("qemu:///system,qemu:///session", "linux", "local", ["qemu:///system", "qemu:///session"]),
    ("qemu+ssh://alice:password@box/system?key=secret,qemu+ssh://bob:other@box/session?token=hidden", "linux", "box",
     ["qemu+ssh://box/system", "qemu+ssh://box/session"]),
    ("qemu+ssh://utm/system?token=secret", "darwin", "utm", ["UTM", "qemu+ssh://utm/system"]),
])
def test_backends_rejects_duplicate_labels_without_actions_or_secrets(monkeypatch, uris, platform, label, connections):
    monkeypatch.undo()
    monkeypatch.setattr(vms, "_BACKENDS", None)
    monkeypatch.setattr(vms.sys, "platform", platform)
    monkeypatch.setattr(vms.Path, "exists", lambda p: True)
    monkeypatch.setenv("GUESTPILOT_LIBVIRT", uris)
    monkeypatch.setattr(LibvirtBackend, "_virsh", lambda *a, **k: pytest.fail("must reject before VM actions"))
    with pytest.raises(VmError, match=f"duplicate backend label '{label}'") as exc:
        vms.start("web")
    assert all(c in str(exc.value) for c in connections)
    assert all(s not in str(exc.value) for s in ("alice", "password", "bob", "other", "secret", "hidden", "token", "key="))
    assert vms._BACKENDS is None


def test_unique_backend_labels_preserve_qualified_names(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(vms, "_BACKENDS", None)
    monkeypatch.setattr(vms.sys, "platform", "darwin")
    monkeypatch.setattr(vms.Path, "exists", lambda p: True)
    monkeypatch.setenv("GUESTPILOT_LIBVIRT", "qemu:///system,qemu+ssh://me@box:2222/system")
    from guestpilot import utm

    monkeypatch.setattr(utm.UtmBackend, "closed", lambda b: False)
    monkeypatch.setattr(utm.UtmBackend, "list_vms", lambda b: [Vm("utm-id", "web", "started", "utm", b.label)])
    monkeypatch.setattr(LibvirtBackend, "list_vms", lambda b: [Vm(b.label + "-id", "web", "started", "libvirt", b.label)])
    pool = vms.backends()
    assert [b.label for b in pool] == ["utm", "local", "box"]
    assert [b.uri for b in pool[1:]] == ["qemu:///system", "qemu+ssh://me@box:2222/system"]
    assert vms.backends() is pool
    for label in ("utm", "local", "box"):
        assert vms.find(f"web@{label}").id == label + "-id"


def test_backends_reads_libvirt_uris_from_the_environment(monkeypatch):
    monkeypatch.undo()  # conftest stubs backends(); this test needs the real one
    monkeypatch.setattr(vms, "_BACKENDS", None)
    monkeypatch.setattr(vms.sys, "platform", "linux")
    monkeypatch.delenv("UTM_MCP_LIBVIRT", raising=False)
    monkeypatch.setenv("GUESTPILOT_LIBVIRT", "qemu:///system, qemu+ssh://box/system")
    assert [b.uri for b in vms.backends()] == ["qemu:///system", "qemu+ssh://box/system"]
    monkeypatch.setattr(vms, "_BACKENDS", None)  # the pre-rename name still works
    monkeypatch.delenv("GUESTPILOT_LIBVIRT")
    monkeypatch.setenv("UTM_MCP_LIBVIRT", "qemu:///system")
    assert [b.uri for b in vms.backends()] == ["qemu:///system"]
