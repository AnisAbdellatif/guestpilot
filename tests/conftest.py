import pytest

from guestpilot import guest, utm, vms


@pytest.fixture(autouse=True)
def fresh_helper_caches():
    """Resolved connections and endpoints are cached per VM name: a stale port from an earlier test's server must not leak
    (a dead localhost port is refused at once on POSIX but only after ~2 s on Windows)."""
    guest._conn.clear()
    guest._ep.clear()
    yield
    guest._conn.clear()
    guest._ep.clear()


@pytest.fixture(autouse=True)
def not_mac(monkeypatch):
    """No test VM exists: say every guest is a QEMU one unless the test says otherwise."""
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)


@pytest.fixture(autouse=True)
def no_hypervisor(monkeypatch, request):
    """Tests never reach UTM or libvirt: no backends, and a guest address is reached directly."""
    monkeypatch.setattr(vms, "backends", lambda: [])
    monkeypatch.setattr(vms, "endpoint", lambda vm, ip, port: (ip, port))
    if request.module.__name__ == "test_libvirt":
        return  # it tests the real vms functions
    # the vms entry points reach UTM through the utm module, whose functions tests fake one by one
    monkeypatch.setattr(vms, "backend_of", lambda v: utm.UtmBackend())
    for name in ("find", "start", "stop", "ips", "execute", "snapshots"):
        monkeypatch.setattr(vms, name, lambda *a, _n=name, **k: getattr(utm, _n)(*a, **k))
    monkeypatch.setattr(vms, "peer_ip", lambda vm, ip: utm.UtmBackend().peer_ip(None, ip))


@pytest.fixture
def utm_qmp(monkeypatch):
    """Every VM name is a UTM VM, so qmp.* reaches its socket code (which the test fakes)."""
    monkeypatch.setattr(vms, "backends", lambda: [utm.UtmBackend()])
    monkeypatch.setattr(vms, "find", lambda ref: vms.Vm(ref, ref, "started", "qemu"))
