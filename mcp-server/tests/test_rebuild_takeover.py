"""A frozen rebuild runner that wakes up must not restart the editor again (ClickUp 17tm467jvm1).

2026-12-24: the PC froze, runners missed heartbeats, new ones took over, the old ones never noticed
and three of them restarted the shared editor one after another. Stopped clock, fake pids, no
editor; the only real processes are trivial Python sleepers.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

from tests._rebuild_fakes import FakeRestart, P, _state
from unreal_agent_player import coordination as coord
from unreal_agent_player import rebuild_broker as rb

OLD, NEW, CHILD = 910_001, 910_002, 910_003


@pytest.fixture
def procs(monkeypatch):
    """Fake process table: pid -> start time. Pids outside it keep the real answer."""
    table = {OLD: 1.0, NEW: 2.0}
    real_alive, real_start = coord._pid_alive, coord._proc_start
    monkeypatch.setattr(coord, "_pid_alive", lambda pid: int(pid or 0) in table
                        or (int(pid or 0) < 900_000 and real_alive(pid)))
    monkeypatch.setattr(coord, "_proc_start", lambda pid: table.get(int(pid or 0))
                        if int(pid or 0) >= 900_000 else real_start(pid))
    return table


def _as(monkeypatch, pid):
    monkeypatch.setattr(rb, "_my_pid", lambda: pid)


def _register(**fields):
    with rb._locked(P):
        st = rb._load(P)
        st["runner"] = fields
        rb._save(P, st)


def _running_run(st_fields, run_fields):
    """A state as a runner leaves it in the middle of a restart."""
    with rb._locked(P):
        st = rb._load(P)
        st["runner"] = {"pid": OLD, "proc_start": 1.0, "state": "running", "run_id": "r1",
                        **st_fields}
        st["runs"] = [{"id": "r1", "result": "running", "started_at": 0.0,
                       "batch": [q["id"] for q in st["requests"]], **run_fields}]
        rb._save(P, st)


def _raw():
    return rb._state_path(P).read_text(encoding="utf-8")


def test_runner_that_overslept_does_nothing_after_takeover(proj_root, spawns, clock, procs,
                                                          monkeypatch):
    rb.request(P, agent="a1", task="one")
    old_run, new_run = FakeRestart(clock), FakeRestart(clock)
    seen = {}

    def freeze(seconds):
        monkeypatch.setattr(rb, "_sleep", clock.sleep)
        clock.t += rb.RUNNER_STALE + 1              # the PC froze; OLD is still a live process
        _as(monkeypatch, NEW)
        seen["new"] = rb.serve(P, run=new_run)
        seen["state"] = _raw()
        _as(monkeypatch, OLD)

    monkeypatch.setattr(rb, "_sleep", freeze)
    _as(monkeypatch, OLD)
    old = rb.serve(P, run=old_run)
    assert seen["new"] == {"ok": True, "served_runs": 1}
    assert old == {"ok": True, "served_runs": 0, "replaced": True}
    assert old_run.calls == [] and len(new_run.calls) == 1       # exactly one restart
    assert _raw() == seen["state"]                               # OLD wrote nothing more


def test_replaced_just_before_the_restart_never_launches_it(proj_root, spawns, clock, procs,
                                                           monkeypatch):
    rb.request(P, agent="a1", task="one")
    other = {"pid": NEW, "proc_start": 2.0, "state": "window", "started_at": 5.0}
    real_env = rb.restart_env

    def env_then_replaced():
        _register(**other)
        return real_env()

    monkeypatch.setattr(rb, "restart_env", env_then_replaced)
    _as(monkeypatch, OLD)
    fake = FakeRestart(clock)
    out = rb.serve(P, run=fake)
    assert out["replaced"] is True and fake.calls == []
    assert _state()["runner"] == other


def test_replaced_during_the_restart_writes_nothing(proj_root, spawns, clock, procs, monkeypatch):
    rb.request(P, agent="a1", task="one")
    seen = {}

    def takeover():
        _register(pid=NEW, proc_start=2.0, state="window", started_at=clock.t)
        seen["state"] = _raw()

    _as(monkeypatch, OLD)
    fake = FakeRestart(clock, during=takeover)
    out = rb.serve(P, run=fake)
    assert out["replaced"] is True and len(fake.calls) == 1
    assert _raw() == seen["state"]


def test_silent_runner_with_a_live_restart_keeps_the_job(proj_root, spawns, clock, procs,
                                                        monkeypatch):
    rb.request(P, agent="a1", task="one")
    procs[CHILD] = 3.0
    child = {"pid": CHILD, "proc_start": 3.0}
    _running_run({"heartbeat_at": clock.t, "restart": child}, {"restart": child})
    clock.t += rb.RUNNER_HUNG * 3
    w = rb.wait(P, agent="a1", seconds=0)
    assert w["still_waiting"] and "runner_started" not in w and spawns == [P]
    _as(monkeypatch, NEW)
    assert rb.serve(P, run=FakeRestart(clock))["already_running"] == OLD


def test_silent_runner_mid_run_gets_longer_before_takeover(proj_root, spawns, clock, procs):
    """The restart finished during the freeze: the old runner must get to record it."""
    rb.request(P, agent="a1", task="one")
    _running_run({"heartbeat_at": clock.t}, {})
    clock.t += rb.RUNNER_STALE + 1
    assert rb.status(P)["runner_alive"] is True
    clock.t += rb.RUNNER_HUNG
    rb.wait(P, agent="a1", seconds=0)
    assert spawns == [P, P]


def test_reused_pid_is_not_the_runner(proj_root, spawns, clock, procs):
    rb.request(P, agent="a1", task="one")
    _register(pid=OLD, proc_start=999.0, state="window", heartbeat_at=clock.t)
    rb.wait(P, agent="a1", seconds=0)
    assert spawns == [P, P]


def test_orphaned_restart_is_waited_for_not_doubled(proj_root, spawns, clock, procs, monkeypatch):
    """The runner died but its restart is still going: no second restart beside it."""
    rb.request(P, agent="a1", task="one")
    procs[CHILD] = 3.0
    child = {"pid": CHILD, "proc_start": 3.0}
    _running_run({"heartbeat_at": clock.t, "restart": child}, {"restart": child})
    del procs[OLD]
    ends_at = clock.t + 1000

    def sleep(seconds):
        clock.sleep(seconds)
        if clock.t >= ends_at:
            procs.pop(CHILD, None)

    monkeypatch.setattr(rb, "_sleep", sleep)
    _as(monkeypatch, NEW)
    fake = FakeRestart(clock)
    assert rb.serve(P, run=fake)["served_runs"] == 1
    assert len(fake.calls) == 1 and fake.calls[0]["at"] >= ends_at
    assert [r["result"] for r in _state()["runs"]] == ["failed", "ok"]


def test_running_restart_is_recorded_with_its_start_time(proj_root, spawns, clock, procs,
                                                        monkeypatch):
    rb.request(P, agent="a1", task="one")
    procs[CHILD] = 3.0
    seen = {}

    def run(cmd, env, log, heartbeat):
        heartbeat(CHILD)
        seen.update(json.loads(_raw()))
        return 0

    _as(monkeypatch, OLD)
    rb.serve(P, run=run)
    want = {"pid": CHILD, "proc_start": 3.0}
    assert seen["runner"]["restart"] == want and seen["runs"][-1]["restart"] == want
    assert seen["runner"]["proc_start"] == 1.0


# --- run_command cancels its own restart only while that restart has not touched the editor ------

def _child(tmp_path, first_line):
    done = tmp_path / "done"
    code = (f"import time,pathlib;print({first_line!r},flush=True);time.sleep(3);"
            f"pathlib.Path({str(done)!r}).write_text('x')")
    return [sys.executable, "-c", code], done


def _replaced_after(log, text):
    def heartbeat(child_pid=0):
        if text in log.read_text(encoding="utf-8", errors="replace"):
            raise rb.RunnerReplaced()
    return heartbeat


@pytest.mark.parametrize("line,cancelled", [
    ("[Restart-Editor] held by owner -- waiting", True),
    ("[Restart-Editor] Editor shutdown in 3 ...", True),
    ("[Restart-Editor] Killing editor now.", False),
    ("[Restart-Editor] Stopping SchoolsOut editor (PID=1)...", False),
    ("[Restart-Editor] No SchoolsOut editor running.", False),
])
def test_replaced_runner_cancels_only_a_waiting_restart(tmp_path, monkeypatch, line, cancelled):
    monkeypatch.setattr(rb, "HEARTBEAT_EVERY", 0.0)
    cmd, done = _child(tmp_path, line)
    log = tmp_path / "run.log"
    # An earlier attempt's kill line in the same log says nothing about this child.
    log.write_text("[Restart-Editor] Killing editor now.\n" if cancelled else "", encoding="utf-8")
    marker = line if not cancelled else line[-12:]
    rc = rb.run_command(cmd, dict(os.environ), log, _replaced_after(log, marker))
    assert done.exists() is (not cancelled)
    assert (rc == rb.EXIT_CANCELLED) is cancelled
