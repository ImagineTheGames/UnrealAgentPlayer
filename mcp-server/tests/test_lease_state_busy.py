"""The lease file held open past the sharing retry is a busy answer, never a traceback.

ClickUp 17tm466t214: `atomic_write_text` rides out a sharing violation for about 2 s, then raises
PermissionError. It escaped `acquire` / `release` / `status` / `heartbeat` as a traceback.
The hold here is a real Windows handle opened without FILE_SHARE_DELETE; the retry budget is
shrunk so "longer than the budget" does not cost 2 s per save.
"""

import contextlib
import json
import sys
import threading
import time

import pytest

from unreal_agent_player import atomic_io, cli
from unreal_agent_player import coordination as c

pytestmark = pytest.mark.skipif(sys.platform != "win32",
                                reason="Windows sharing violation: os.replace over an open file")

PROJ = "statebusy"


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setattr(atomic_io, "SHARING_RETRIES", 3)
    monkeypatch.setattr(c, "POLL_SECONDS", 0.05)


@contextlib.contextmanager
def _held(path):
    """Hold `path` open so that it can be read but not replaced."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE (no DELETE), OPEN_EXISTING
    h = k.CreateFileW(str(path), 0x80000000, 0x1 | 0x2, None, 3, 0, None)
    assert h != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    try:
        yield
    finally:
        k.CloseHandle(h)


def _state_file_intact(before: str):
    path = c._lease_path(PROJ)
    assert path.read_text(encoding="utf-8") == before
    assert not list(path.parent.glob("*.tmp"))


@pytest.mark.parametrize("argv", [
    ["acquire", "shared", "--agent", "new", "--wait", "0.3"],
    ["acquire", "exclusive", "--agent", "new", "--wait", "0"],
    ["acquire", "shared", "--agent", "new", "--wait", "60", "--max-block", "0.3"],
    ["wait", "--agent", "new", "--seconds", "0.3"],
    ["release", "--agent", "holder", "--force"],
    ["heartbeat", "--agent", "holder"],
    ["status"],
])
def test_every_lease_verb_answers_busy(argv, capsys):
    c.acquire(PROJ, "shared", agent="holder", pid=0, wait=0, ttl=300)
    path = c._lease_path(PROJ)
    before = path.read_text(encoding="utf-8")
    capsys.readouterr()

    with _held(path):
        rc = cli.main(["lease", *argv, "--project", PROJ])      # must return, not raise

    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["ok"] is False and out["busy"] is True, out
    # Never "your place is kept" for a caller that was never written down.
    assert not out.get("still_waiting"), out
    _state_file_intact(before)


def _queue_two():
    c.acquire(PROJ, "exclusive", agent="holder", pid=0, wait=0, ttl=300)
    for name in ("first", "second"):
        res = c.acquire(PROJ, "exclusive", agent=name, pid=0, wait=60, ttl=300, max_block=0)
        assert res["still_waiting"], res


def test_parked_waiter_is_told_its_place_is_kept():
    _queue_two()
    path = c._lease_path(PROJ)
    before = path.read_text(encoding="utf-8")

    with _held(path):
        res = c.wait_turn(PROJ, agent="first", seconds=0.3)

    assert res["still_waiting"] and res["busy"], res
    assert res["state_write_failures"] >= 1
    _state_file_intact(before)
    assert [w["agent"] for w in c._load(PROJ)["waiters"]] == ["first", "second"]


def test_blocked_waiter_rides_out_the_hold_and_keeps_fifo_order(monkeypatch):
    c.acquire(PROJ, "exclusive", agent="holder", pid=0, wait=0, ttl=300)
    result: dict = {}

    def waiter():
        try:
            result.update(c.acquire(PROJ, "exclusive", agent="first", pid=0, wait=60, ttl=300))
        except BaseException as exc:      # the traceback this ticket is about
            result["raised"] = repr(exc)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    end = time.time() + 10
    while time.time() < end and not c._queue_position(c._load(PROJ), "first"):
        time.sleep(0.02)
    c.acquire(PROJ, "exclusive", agent="second", pid=0, wait=60, ttl=300, max_block=0)

    real_save = c._save
    failures: list = []

    def counting_save(project, state):
        try:
            real_save(project, state)
        except c.LeaseStateBusy:
            failures.append(1)
            raise

    monkeypatch.setattr(c, "_save", counting_save)
    with _held(c._lease_path(PROJ)):
        end = time.time() + 10
        while time.time() < end and len(failures) < 3:
            time.sleep(0.02)
        assert len(failures) >= 3 and thread.is_alive(), (failures, result)

    assert [w["agent"] for w in c._load(PROJ)["waiters"]] == ["first", "second"]
    c.release(PROJ, agent="holder")
    thread.join(20)
    assert result.get("granted"), result
    assert [w["agent"] for w in c._load(PROJ)["waiters"]] == ["second"]


def test_release_reports_a_machine_hold_it_could_not_free(capsys):
    c.acquire(PROJ, "exclusive", agent="holder", pid=0, wait=0, ttl=300)
    assert c.acquire_machine(PROJ, agent="holder", pid=0, wait=0)["granted"]
    capsys.readouterr()

    with _held(c._lease_path(c.MACHINE_SENTINEL)):
        rc = cli.main(["lease", "release", "--agent", "holder", "--force", "--project", PROJ])

    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["busy"] is True and out["released"] is True, out
    assert c._load(PROJ)["exclusive"] is None
    assert c._load(c.MACHINE_SENTINEL)["exclusive"]["agent"] == "holder"
