import pytest

from utm_mcp import guest


@pytest.fixture(autouse=True)
def not_mac(monkeypatch):
    """No test VM exists: say every guest is a QEMU one unless the test says otherwise."""
    monkeypatch.setattr(guest, "is_mac", lambda vm: False)
