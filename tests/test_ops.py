import asyncio
import base64
import json
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from guestpilot import guest, ops, utm, vms


def decode(argv):
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    return base64.b64decode(argv[4]).decode("utf-16-le")


@pytest.mark.parametrize(
    "raw, literal",
    [
        ("plain", "'plain'"),
        ("it's", "'it''s'"),
        ("'; Remove-Item C:\\x; '", "'''; Remove-Item C:\\x; '''"),
        ("$(calc) `n $env:PATH", "'$(calc) `n $env:PATH'"),
        ("a\nb\r\nc", "'a\nb\r\nc'"),
        ("curly ’ and ‘ ‚ ‛", "'curly ’’ and ‘‘ ‚‚ ‛‛'"),
        ('say "hi"', "'say \"hi\"'"),
    ],
)
def test_ps_str_only_escapes_quote_characters(raw, literal):
    assert ops._ps_str(raw) == literal


def test_ps_str_never_leaves_an_odd_run_of_quotes():
    for raw in ["'", "''", "'''", "’", "a’‘b'c", "x" + "'" * 7]:
        body = ops._ps_str(raw)[1:-1]
        runs, run = [], 0
        for c in body + "x":
            if c in ops._QUOTES:
                run += 1
            else:
                runs.append(run)
                run = 0
        assert all(n % 2 == 0 for n in runs), raw


def test_ps_str_rejects_nul():
    with pytest.raises(utm.UtmError):
        ops._ps_str("a\x00b")


@pytest.mark.parametrize("bad", ["System'; calc; '", "Sys\ntem", "", "a;b", "a$b", "a`b", "a|b", "a\"b", "System\n"])
def test_log_and_provider_names_reject_everything_but_plain_names(bad):
    with pytest.raises(utm.UtmError):
        ops._events_script(bad, None, None, 60, None, 50)
    with pytest.raises(utm.UtmError):
        ops._events_script("System", bad, None, 60, None, 50)


def test_log_and_provider_names_accept_real_channels():
    s = ops._events_script("Microsoft-Windows-Kernel-Power/Thermal-Operational", "Microsoft-Windows-Kernel-Power", "error", 90, None, 5)
    assert "LogName = 'Microsoft-Windows-Kernel-Power/Thermal-Operational'" in s
    assert "$f.ProviderName = 'Microsoft-Windows-Kernel-Power'" in s
    assert "$f.Level = 2" in s and "AddMinutes(-90)" in s and "$n = 5" in s


@pytest.mark.parametrize(
    "kwargs",
    [
        {"level": "fatal"},
        {"since_minutes": 0},
        {"since_minutes": "5; calc"},
        {"since_minutes": True},
        {"max": 0},
        {"max": 1001},
        {"max": 1.5},
    ],
)
def test_events_validate_levels_and_integers(kwargs):
    base = dict(log="System", provider=None, level=None, since_minutes=60, contains=None, max=50)
    with pytest.raises(utm.UtmError):
        ops._events_script(**{**base, **kwargs})


def test_hostile_contains_stays_inside_one_literal():
    evil = "'; Remove-Item C:\\x; '"
    s = ops._events_script("System", None, None, 60, evil, 50)
    assert "$c = '''; Remove-Item C:\\x; '''" in s
    # the only place the text occurs is that literal
    assert s.count("Remove-Item") == 1
    assert "-like" not in s.split("$c =")[1]


def test_level_names_map_to_event_levels():
    for name, n in {"critical": 1, "error": 2, "warning": 3, "info": 4}.items():
        assert f"$f.Level = {n}" in ops._events_script("System", None, name, 60, None, 50)


@pytest.fixture
def guest_vm(monkeypatch):
    seen = {"argv": []}

    def execute(vm, argv, timeout=60):
        seen["argv"].append(argv)
        return seen.get("result", utm.ExecResult(0, "[]\n", "", False))

    monkeypatch.setattr(vms, "execute", execute)
    monkeypatch.setattr(guest, "is_windows", lambda vm: seen.get("windows", True))
    return seen


def test_events_sends_the_script_encoded_and_no_events_is_an_empty_list(guest_vm):
    out = asyncio.run(ops.vm_events("vm", contains="'; Remove-Item C:\\x; '"))
    assert out == "[]"
    argv = guest_vm["argv"][0]
    assert len(argv) == 5
    script = decode(argv)
    assert "Remove-Item" in script and "'''; Remove-Item C:\\x; '''" in script
    assert "Remove-Item" not in " ".join(argv[:4])


def test_events_error_from_powershell_is_raised(guest_vm):
    guest_vm["result"] = utm.ExecResult(1, "", "Get-WinEvent : boom", False)
    with pytest.raises(utm.UtmError, match="boom"):
        asyncio.run(ops.vm_events("vm"))


def test_guest_and_ops_ps_share_encoded_runner_and_keep_errors(guest_vm):
    guest_vm["result"] = utm.ExecResult(0, " ok \n", "", False)
    assert guest._ps("vm", "Write-Output 'ok'") == "ok"
    assert decode(guest_vm["argv"][0]) == "[Console]::OutputEncoding = [Text.Encoding]::UTF8\nWrite-Output 'ok'"

    guest_vm["result"] = utm.ExecResult(None, "", "still running", True)
    with pytest.raises(utm.UtmError, match="timed out after 12s"):
        asyncio.run(ops._ps("vm", "Start-Sleep 99", timeout=12))

    guest_vm["result"] = utm.ExecResult(2, "", "x" * 600, False)
    with pytest.raises(utm.UtmError) as guest_exc:
        guest._ps("vm", "exit 2")
    with pytest.raises(utm.UtmError) as ops_exc:
        asyncio.run(ops._ps("vm", "exit 2"))
    assert len(str(guest_exc.value).split(": ", 1)[1]) == 600
    assert len(str(ops_exc.value).split(": ", 1)[1]) == 500


def test_events_refuse_linux_guests(guest_vm):
    guest_vm["windows"] = False
    with pytest.raises(utm.UtmError, match="not Windows"):
        asyncio.run(ops.vm_events("vm"))
    assert guest_vm["argv"] == []


def test_tail_windows_uses_a_literal_path_and_caps_output(guest_vm):
    guest_vm["result"] = utm.ExecResult(0, "x" * 300_000, "", False)
    out = asyncio.run(ops.vm_tail("vm", "C:\\it's\\$(calc).log", 7))
    assert len(out) == ops.MAX_TAIL_BYTES
    script = decode(guest_vm["argv"][0])
    assert "Get-Content -LiteralPath 'C:\\it''s\\$(calc).log' -Tail 7" in script


def test_tail_linux_passes_the_path_as_an_argument_not_through_a_shell(guest_vm):
    guest_vm["windows"] = False
    guest_vm["result"] = utm.ExecResult(0, "a\nb\n", "", False)
    assert asyncio.run(ops.vm_tail("vm", "-n; rm -rf /", 2)) == "a\nb\n"
    assert guest_vm["argv"] == [["tail", "-n", "2", "--", "-n; rm -rf /"]]


def test_tail_rejects_bad_line_counts(guest_vm):
    for n in (0, -3, 100_001, "5"):
        with pytest.raises(utm.UtmError):
            asyncio.run(ops.vm_tail("vm", "f", n))


class Clock:
    def __init__(self, monkeypatch):
        self.t = 0.0
        self.sleeps = []
        monkeypatch.setattr(ops, "_now", lambda: self.t)

        async def sleep(s):
            self.sleeps.append(s)
            self.t += s

        monkeypatch.setattr(ops.asyncio, "sleep", sleep)


def job(text="", running=True, nxt=0):
    return {"id": "i", "running": running, "text": text, "next_offset": nxt, "offset": 0}


def fake_calls(monkeypatch, replies):
    paths = []

    async def call(vm, method, path, body=None, timeout=60):
        paths.append((method, path))
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(ops, "_call", call)
    return paths


def test_job_log_without_wait_returns_the_first_reply(monkeypatch):
    clock = Clock(monkeypatch)
    paths = fake_calls(monkeypatch, [job()])
    r = asyncio.run(ops.vm_job_log("vm", "i", offset=5, max_bytes=100))
    assert r["running"] and clock.sleeps == []
    assert paths == [("GET", "/job?id=i&offset=5&max_bytes=100")]


def test_job_log_waits_for_new_text(monkeypatch):
    clock = Clock(monkeypatch)
    paths = fake_calls(monkeypatch, [job(), job(), job("hello", nxt=5)])
    r = asyncio.run(ops.vm_job_log("vm", "i", wait=10))
    assert r["text"] == "hello" and clock.sleeps == [1, 1] and len(paths) == 3


def test_job_log_returns_when_the_job_ends_without_output(monkeypatch):
    clock = Clock(monkeypatch)
    fake_calls(monkeypatch, [job(), job(running=False)])
    r = asyncio.run(ops.vm_job_log("vm", "i", wait=30))
    assert not r["running"] and clock.sleeps == [1]


def test_job_log_gives_up_after_wait_seconds(monkeypatch):
    clock = Clock(monkeypatch)
    paths = fake_calls(monkeypatch, [job() for _ in range(20)])
    r = asyncio.run(ops.vm_job_log("vm", "i", wait=3))
    assert r["running"] and r["text"] == "" and clock.t == 3 and len(paths) == 4


def test_job_log_ids_are_url_encoded(monkeypatch):
    Clock(monkeypatch)
    paths = fake_calls(monkeypatch, [job()])
    asyncio.run(ops.vm_job_log("vm", "a&b=c d"))
    assert paths[0][1] == "/job?id=a%26b%3Dc+d&offset=0&max_bytes=65536"


def ready_world(monkeypatch, agent, windows=True, info=None):
    """`agent` and `info` are lists consumed one poll at a time (the last entry repeats)."""
    clock = Clock(monkeypatch)

    def ips(vm):
        v = agent[0] if len(agent) == 1 else agent.pop(0)
        if isinstance(v, Exception):
            raise v
        return v

    async def call(vm, method, path, body=None, timeout=60):
        assert (method, path) == ("GET", "/info")
        v = info[0] if len(info) == 1 else info.pop(0)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(vms, "ips", ips)
    monkeypatch.setattr(guest, "is_windows", lambda vm: windows)
    monkeypatch.setattr(ops, "_call", call)
    return clock


ACTIVE = {"user": "windows", "session": "active", "desktop": "Default"}


def test_ready_waits_for_the_agent_then_the_unlocked_helper(monkeypatch):
    err = utm.UtmError("no agent")
    clock = ready_world(
        monkeypatch,
        agent=[err, [], ["10.0.0.2"]],
        info=[guest.HelperError("not running"), {"user": "", "session": "locked", "desktop": "Winlogon"}, ACTIVE],
    )
    r = asyncio.run(ops.vm_ready("vm", timeout=60))
    assert r == {"ready": True, "agent": True, "helper": True, "user": "windows", "session": "active", "desktop": "Default", "waited_s": 12.0}
    assert clock.sleeps == [3, 3, 3, 3]


def test_ready_times_out_with_what_is_missing_instead_of_raising(monkeypatch):
    ready_world(monkeypatch, agent=[utm.UtmError("down")], info=[ACTIVE])
    r = asyncio.run(ops.vm_ready("vm", timeout=7))
    assert r["ready"] is False and r["agent"] is False and r["missing"] == ["guest agent"]
    assert r["waited_s"] == 9.0


def test_ready_reports_a_locked_session(monkeypatch):
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[{"user": "windows", "session": "locked", "desktop": "Winlogon"}])
    r = asyncio.run(ops.vm_ready("vm", timeout=3))
    assert not r["ready"] and r["helper"] is True
    assert r["missing"] == ["session (is 'locked')", "desktop (is 'Winlogon')"]


def test_ready_reports_a_missing_helper(monkeypatch):
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[guest.HelperError("helper not installed")])
    r = asyncio.run(ops.vm_ready("vm", timeout=3))
    assert not r["ready"] and r["agent"] and r["missing"] == ["helper"]


def test_ready_on_linux_without_the_helper_needs_only_the_agent(monkeypatch):
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[guest.HelperError("helper not installed: call vm_helper_install")], windows=False)
    r = asyncio.run(ops.vm_ready("vm"))
    assert r["ready"] and r["helper"] is False and "missing" not in r


def test_ready_on_linux_with_the_helper_needs_user_and_active_session_but_no_desktop(monkeypatch):
    locked = {"user": "xubuntu", "session": "locked", "desktop": None}
    active = {"user": "xubuntu", "session": "active", "desktop": None}
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[locked, active], windows=False)
    r = asyncio.run(ops.vm_ready("vm", timeout=60))
    assert r["ready"] and r["helper"] and r["user"] == "xubuntu" and r["waited_s"] == 3.0
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[{"user": "", "session": "none", "desktop": None}], windows=False)
    r = asyncio.run(ops.vm_ready("vm", timeout=3))
    assert not r["ready"] and r["missing"] == ["user (is None)", "session (is 'none')"]


def test_ready_on_linux_with_a_stopped_helper_is_not_ready(monkeypatch):
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[guest.HelperError("helper not running: call vm_helper_install")], windows=False)
    r = asyncio.run(ops.vm_ready("vm", timeout=3))
    assert not r["ready"] and r["missing"] == ["helper"]


def test_ready_without_need_helper_skips_the_helper(monkeypatch):
    ready_world(monkeypatch, agent=[["10.0.0.2"]], info=[RuntimeError("must not be asked")])
    assert asyncio.run(ops.vm_ready("vm", need_helper=False))["ready"] is True


def test_ps_builds_its_query_and_close_converts_seconds(monkeypatch):
    calls = []

    async def call(vm, method, path, body=None, timeout=60):
        calls.append((method, path, body, timeout))
        return []

    monkeypatch.setattr(ops, "_call", call)
    asyncio.run(ops.vm_ps("vm", name="utm helper", user="NT AUTHORITY\\SYSTEM", sample_ms=500))
    asyncio.run(ops.vm_ps("vm"))
    asyncio.run(ops.vm_close("vm", process="notepad.exe", timeout=7, discard=False))
    asyncio.run(ops.vm_job_start("vm", ["a.exe"]))
    assert calls[0][1] == "/ps?name=utm+helper&user=NT+AUTHORITY%5CSYSTEM&sample_ms=500"
    assert calls[1][1] == "/ps"
    assert calls[2][:3] == ("POST", "/close", {"process": "notepad.exe", "discard": False, "timeout_ms": 7000, "kill": True})
    assert calls[3][2] == {"argv": ["a.exe"], "as": "user", "show": False}


def reboot_world(monkeypatch, states=("started", "stopped"), windows=False, apple=False):
    clock = Clock(monkeypatch)
    calls, budgets = [], []
    machine = vms.Vm("uuid", "vm", states[0], "apple" if apple else "qemu", "host")
    states = list(states)

    def execute(vm, argv, timeout):
        assert vm is machine
        calls.append(("exec", argv))
        budgets.append(timeout)
        return vms.ExecResult(0, "Windows" if windows else "Linux", "", False)

    def listing():
        status = states.pop(0) if len(states) > 1 else states[0]
        return [vms.Vm(machine.id, machine.name, status, machine.backend, machine.host)]

    backend = SimpleNamespace(
        execute=execute, list_vms=listing,
        start=lambda vm: calls.append(("start", vm.id)),
        stop=lambda vm, method: calls.append(("stop", method, clock.t)),
    )
    lookups = []

    def find(vm):
        lookups.append(vm)
        return machine

    monkeypatch.setattr(vms, "find", find)
    monkeypatch.setattr(vms, "backend_of", lambda vm: backend)

    async def ready(vm, timeout=180):
        assert vm == "uuid@host"
        calls.append(("ready", timeout))
        return {"ready": True}

    monkeypatch.setattr(ops, "vm_ready", ready)
    return SimpleNamespace(clock=clock, calls=calls, budgets=budgets, backend=backend, lookups=lookups)


def test_reboot_powers_off_then_starts_from_the_host(monkeypatch):
    w = reboot_world(monkeypatch, states=("started", "started", "stopped"))
    r = asyncio.run(ops.vm_reboot("vm"))
    assert r == {"ready": True, "forced_off": False}
    assert "poweroff" in w.calls[1][1][-1]
    assert w.calls[2:] == [("start", "uuid"), ("ready", 296)]
    assert w.lookups == ["vm"]


def test_reboot_forces_off_a_guest_that_hangs(monkeypatch):
    w = reboot_world(monkeypatch, states=("started",), windows=True)
    w.backend.list_vms = lambda: [vms.Vm("uuid", "vm", "stopped" if any(c[0] == "stop" for c in w.calls) else "started", "qemu", "host")]
    r = asyncio.run(ops.vm_reboot("vm"))
    assert r == {"ready": True, "forced_off": True}
    assert w.calls[1][1] == ["shutdown.exe", "/s", "/t", "0"]
    assert [(c[1], c[2]) for c in w.calls if c[0] == "stop"] == [("force", 120)]


def test_reboot_ignores_the_agent_dropping_during_shutdown(monkeypatch):
    w = reboot_world(monkeypatch, states=("stopped",))
    probe = w.backend.execute

    def execute(vm, argv, timeout):
        if argv[0] == "cmd.exe":
            return probe(vm, argv, timeout)
        raise vms.VmError("The virtual machine is not running.")

    w.backend.execute = execute
    assert asyncio.run(ops.vm_reboot("vm"))["ready"]
    assert ("start", "uuid") in w.calls


@pytest.mark.parametrize("timeout", [0, -1, True, "3", float("nan"), float("inf")])
def test_reboot_rejects_bad_budgets_before_lookup(monkeypatch, timeout):
    w = reboot_world(monkeypatch)
    with pytest.raises(vms.VmError, match="finite positive"):
        asyncio.run(ops.vm_reboot("vm", timeout))
    assert w.lookups == [] and w.calls == []


def test_reboot_deadline_before_force_does_not_force_or_start(monkeypatch):
    w = reboot_world(monkeypatch, states=("started",))
    r = asyncio.run(ops.vm_reboot("vm", 5.5))
    assert not r["ready"] and not r["force_requested"] and not r["forced_off"]
    assert r["state"] == "started" and r["phase"] == "waiting for stop"
    assert w.clock.t == 5.5 and w.clock.sleeps[-1] == 1.5
    assert not any(c[0] in ("stop", "start") for c in w.calls)


def test_reboot_guest_never_stops_after_force(monkeypatch):
    w = reboot_world(monkeypatch, states=("started",))
    r = asyncio.run(ops.vm_reboot("vm", 125))
    assert not r["ready"] and r["forced_off"] and r["force_requested"]
    assert w.clock.t == 125 and r["state"] == "started"
    assert [c for c in w.calls if c[0] == "stop"] == [("stop", "force", 120)]
    assert not any(c[0] == "start" for c in w.calls)


def test_reboot_confirmed_stop_passes_only_fractional_remaining_budget(monkeypatch):
    w = reboot_world(monkeypatch, states=("stopped",))
    listing = w.backend.list_vms

    def slow_listing():
        w.clock.t += 4.75
        return listing()

    w.backend.list_vms = slow_listing
    assert asyncio.run(ops.vm_reboot("vm", 5))["ready"]
    assert w.calls[-1] == ("ready", 0.25)
    assert w.budgets == [5, 5]


def test_reboot_stop_observed_after_expiry_does_not_start(monkeypatch):
    w = reboot_world(monkeypatch, states=("stopped",))
    listing = w.backend.list_vms

    def slow_listing():
        w.clock.t = 5
        return listing()

    w.backend.list_vms = slow_listing
    r = asyncio.run(ops.vm_reboot("vm", 5))
    assert not r["ready"] and r["phase"] == "waiting for stop"
    assert not any(c[0] == "start" for c in w.calls)


def test_reboot_slow_probe_never_submits_shutdown(monkeypatch):
    w = reboot_world(monkeypatch)
    probe = w.backend.execute

    def slow_probe(vm, argv, timeout):
        w.clock.t = 4
        return probe(vm, argv, timeout)

    w.backend.execute = slow_probe
    r = asyncio.run(ops.vm_reboot("vm", 4))
    assert not r["ready"] and r["phase"] == "OS detection"
    assert len(w.calls) == 1 and w.calls[0][1][0] == "cmd.exe"
    assert r["requests"] == {}


def test_reboot_force_threshold_starts_after_shutdown_submission(monkeypatch):
    w = reboot_world(monkeypatch, states=("started",))
    execute = w.backend.execute

    def slow_probe(vm, argv, timeout):
        if argv[0] == "cmd.exe":
            w.clock.t += 10
        return execute(vm, argv, timeout)

    w.backend.execute = slow_probe
    r = asyncio.run(ops.vm_reboot("vm", 125))
    assert not r["force_requested"] and not any(c[0] == "stop" for c in w.calls)


@pytest.mark.parametrize("phase", ["shutdown", "force-off", "start"])
def test_reboot_slow_dispatch_is_not_retried_or_claimed_acknowledged(monkeypatch, phase):
    w = reboot_world(monkeypatch, states=("stopped",) if phase == "start" else ("started",), apple=phase == "shutdown")
    limit = 125 if phase == "force-off" else 3
    requests = []

    def slow(*args):
        requests.append(args)
        w.clock.t = limit

    if phase == "start":
        w.backend.start = slow
    else:
        w.backend.stop = slow
    r = asyncio.run(ops.vm_reboot("vm", limit))
    assert not r["ready"] and r["phase"] == phase
    # The fake completed, but the caller has no timely acknowledgement to rely on.
    assert r["command_status"] == "in_flight_outcome_unknown"
    assert len(requests) == 1 and not r["forced_off"]
    assert r["requests"][phase] == "in_flight_outcome_unknown"
    assert r["force_requested"] == (phase == "force-off")


def test_reboot_deadline_between_lookup_and_dispatch_never_submits(monkeypatch):
    w = reboot_world(monkeypatch, apple=True)
    backend_of = vms.backend_of

    def delayed_backend(vm):
        w.clock.t = 1
        return backend_of(vm)

    monkeypatch.setattr(vms, "backend_of", delayed_backend)
    r = asyncio.run(ops.vm_reboot("vm", 1))
    assert r["command_status"] == "not_submitted" and not w.calls


def test_reboot_hung_lookup_cannot_later_dispatch(monkeypatch):
    # Use a separate event loop: asyncio.run waits for abandoned threads on shutdown.
    w = reboot_world(monkeypatch)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    machine = vms.Vm("uuid", "vm", "started", "apple", "host")

    def find(vm):
        entered.set()
        release.wait(2)
        finished.set()
        return machine

    monkeypatch.setattr(vms, "find", find)
    loop = asyncio.new_event_loop()
    try:
        r = loop.run_until_complete(ops.vm_reboot("vm", 0.03))
        assert entered.is_set() and not r["ready"] and r["phase"] == "lookup"
        release.set()
        assert finished.wait(1)
        assert w.calls == []
    finally:
        release.set()
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def test_reboot_queued_dispatch_checks_budget_inside_worker(monkeypatch):
    w = reboot_world(monkeypatch, apple=True)
    to_thread = asyncio.to_thread
    queued = 0

    async def delayed(fn, *args):
        nonlocal queued
        queued += 1
        if queued == 2:
            w.clock.t = 1
        return await to_thread(fn, *args)

    monkeypatch.setattr(ops.asyncio, "to_thread", delayed)
    r = asyncio.run(ops.vm_reboot("vm", 1))
    assert r["command_status"] == "not_submitted" and not w.calls


def test_reboot_hung_shutdown_reports_unknown_and_never_retries(monkeypatch):
    w = reboot_world(monkeypatch, apple=True)
    release, finished = threading.Event(), threading.Event()
    requests = []

    def stop(vm, method):
        requests.append((vm.id, method))
        release.wait(2)
        finished.set()

    w.backend.stop = stop
    loop = asyncio.new_event_loop()
    try:
        r = loop.run_until_complete(ops.vm_reboot("vm", 0.05))
        assert not finished.is_set() and not r["ready"]
        assert r["command_status"] == "in_flight_outcome_unknown"
        assert r["requests"] == {"shutdown": "in_flight_outcome_unknown"}
        release.set()
        assert finished.wait(1)
        assert requests == [("uuid", "request")] and w.calls == []
        assert r["requests"] == {"shutdown": "in_flight_outcome_unknown"}
    finally:
        release.set()
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def test_reboot_bounds_readiness_even_if_it_ignores_budget(monkeypatch):
    w = reboot_world(monkeypatch, states=("stopped",))

    async def stuck(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(ops, "vm_ready", stuck)
    r = asyncio.run(ops.vm_reboot("vm", 0.3))
    assert not r["ready"] and r["phase"] == "readiness"
    assert ("start", "uuid") in w.calls


def test_events_filter_stream_before_count_without_prefilter_cap():
    s = ops._events_script("System", None, None, 60, "needle", 2)
    assert s.index("Get-WinEvent") < s.index("Where-Object") < s.index("Select-Object -First 2")
    assert "-MaxEvents" not in s and "5000" not in s and "$e =" not in s
    assert "OrdinalIgnoreCase" in s and "ConvertTo-Json -InputObject $r" in s
    plain = ops._events_script("System", None, None, 60, None, 2)
    assert "-MaxEvents $n" in plain


def test_events_timeout_is_an_error_not_an_empty_list(guest_vm):
    guest_vm["result"] = vms.ExecResult(0, "[]", "", True)
    with pytest.raises(vms.VmError, match="timed out"):
        asyncio.run(ops.vm_events("vm"))


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell is not installed")
@pytest.mark.parametrize("mode,contains,count,ids", [
    ("late", "NEEDLE[.]", 1, [5001]),
    ("late", "absent", 1, []),
    ("many", "needle[.]", 2, [1, 2]),
    ("none", "needle", 2, []),
    ("many", None, 1, [1]),
    ("error", "needle", 2, None),
])
def test_events_generated_pipeline_in_powershell(mode, contains, count, ids):
    fixture = r"""
function Get-WinEvent {
    [CmdletBinding()] param($FilterHashtable, [int]$MaxEvents = 6000)
    if ($mode -eq 'none') {
        $PSCmdlet.ThrowTerminatingError([Management.Automation.ErrorRecord]::new(
            [Exception]::new('no events'), 'NoMatchingEventsFound',
            [Management.Automation.ErrorCategory]::ObjectNotFound, $null))
    }
    if ($mode -eq 'error') { throw 'native failure' }
    for ($i = 1; $i -le [Math]::Min(6000, $MaxEvents); $i++) {
        [pscustomobject]@{ TimeCreated = [DateTime]::UtcNow; LevelDisplayName = 'Info';
            ProviderName = 'stub'; Id = $i;
            Message = $(if ($mode -eq 'many' -or $i -eq 5001) { 'needle[.]' } else { 'other' }) }
    }
}
"""
    script = f"$mode = '{mode}'\n" + fixture + ops._events_script("System", "stub", "info", 60, contains, count)
    r = subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)
    if ids is None:
        assert r.returncode != 0 and "native failure" in r.stderr
    else:
        assert r.returncode == 0, r.stderr
        parsed = json.loads(r.stdout)
        assert isinstance(parsed, list) and [e["id"] for e in parsed] == ids
