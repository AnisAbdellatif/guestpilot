import fcntl
import multiprocessing
from pathlib import Path

import pytest

from guestpilot import guest, utm


def _pin_process(state, conn, first, drop):
    utm.STATE_DIR = Path(state)
    if first:
        load = guest._load_pins

        def paused_load():
            pins = load()
            conn.send("snapshot")
            assert conn.recv() == "release"
            return pins

        guest._load_pins = paused_load
    else:
        flock = fcntl.flock

        def observed_flock(fd, operation):
            try:
                flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                conn.send("blocked")
                flock(fd, operation)
            else:
                conn.send("unblocked")

        fcntl.flock = observed_flock
    if drop:
        guest._drop_pin("remove")
    else:
        guest._set_pin("first" if first else "second", "a" if first else "b")
    conn.send("done")
    conn.close()


def _receive(conn):
    assert conn.poll(10), "pin worker did not reach synchronization point"
    return conn.recv()


@pytest.mark.parametrize("drop", [False, True])
def test_pin_writers_serialize_across_processes(monkeypatch, tmp_path, drop):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    guest._set_pin("remove", "old")
    lock_inode = (tmp_path / "helper-pins.lock").stat().st_ino
    ctx = multiprocessing.get_context("spawn")
    parent1, child1 = ctx.Pipe()
    parent2, child2 = ctx.Pipe()
    first = ctx.Process(target=_pin_process, args=(str(tmp_path), child1, True, False))
    second = ctx.Process(target=_pin_process, args=(str(tmp_path), child2, False, drop))
    try:
        first.start()
        assert _receive(parent1) == "snapshot"
        second.start()
        assert _receive(parent2) == "blocked"
        parent1.send("release")
        assert _receive(parent1) == "done"
        assert _receive(parent2) == "done"
        first.join(10)
        second.join(10)
        assert first.exitcode == second.exitcode == 0
    finally:
        for process in (first, second):
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(10)
        for conn in (parent1, parent2, child1, child2):
            conn.close()
    expected = {"first": "a"} if drop else {"remove": "old", "first": "a", "second": "b"}
    assert guest._load_pins() == expected
    assert (tmp_path / "helper-pins.lock").stat().st_ino == lock_inode
    assert (tmp_path / "helper-pins.json").stat().st_mode & 0o777 == 0o600


def test_pin_writer_releases_locks_on_exception(monkeypatch, tmp_path):
    monkeypatch.setattr(utm, "STATE_DIR", tmp_path)
    with monkeypatch.context() as patch:
        def fail(pins):
            raise OSError("disk failure")

        patch.setattr(guest, "_save_pins", fail)
        with pytest.raises(OSError, match="disk failure"):
            guest._set_pin("broken", "a")
    assert guest._pins_lock.acquire(blocking=False)
    guest._pins_lock.release()
    with (tmp_path / "helper-pins.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    guest._set_pin("working", "b")
    assert guest._load_pins() == {"working": "b"}
