"""A busy state lock is not a failed rebuild.

2026-12-22 15:08: the runner's heartbeat could not take the broker lock within 10s, the exception
left the restart call, and seven requests were marked failed although no build was broken (and the
restart child was left running).

Fakes only: fake clock, mocked restart, lock files written by hand. The one real process is a
trivial Python child.
"""
from __future__ import annotations

import os
import sys

import pytest

from tests._rebuild_fakes import FakeRestart, P, _state
from unreal_agent_player import coordination as coord
from unreal_agent_player import rebuild_broker as rb

DEAD_PID = 999_999_999
OTHER_PID = 888_888_888


@pytest.fixture(autouse=True)
def _fake_pids(monkeypatch):
    monkeypatch.setattr(coord, "_pid_alive", lambda pid: pid in (OTHER_PID, os.getpid()))


class Holder:
    """Another process holding the lock. It stays fresh (never stale) until `release_after` fake
    seconds have passed."""

    def __init__(self, clock, monkeypatch, release_after: float | None = None):
        self.clock, self.release_after = clock, release_after
        self.until = None
        self.held = False
        monkeypatch.setattr(rb, "_sleep", self.sleep)

    def take(self, pid: int = OTHER_PID):
        lp = rb._lock_path(P)
        lp.write_text(f"{pid}:x", encoding="utf-8")
        os.utime(lp, (self.clock.t, self.clock.t))
        self.held = True
        if self.release_after is not None:
            self.until = self.clock.t + self.release_after

    def release(self):
        rb._lock_path(P).unlink(missing_ok=True)
        self.held = False

    def sleep(self, s):
        self.clock.sleep(s)
        if not self.held:
            return
        if self.until is not None and self.clock.t >= self.until:
            self.release()
        else:
            os.utime(rb._lock_path(P), (self.clock.t, self.clock.t))


def _file_seven():
    for i in range(7):
        assert rb.request(P, agent=f"a{i}", task=f"t{i}")["ok"]


def test_lock_held_with_seven_requests_all_served_once(proj_root, spawns, clock, monkeypatch,
                                                       capsys):
    _file_seven()
    holder = Holder(clock, monkeypatch, release_after=300)
    holder.take()
    restart = FakeRestart(clock)

    res = rb.serve(P, window=0, run=restart)

    assert res == {"ok": True, "served_runs": 1}
    assert len(restart.calls) == 1
    st = _state()
    assert [r["result"] for r in st["runs"]] == ["ok"]
    assert len(st["runs"][0]["batch"]) == 7
    assert all(q["served_by"] == st["runs"][0]["id"] for q in st["requests"])
    assert f"waiting for the lock, held by {OTHER_PID}" in capsys.readouterr().err


def test_lock_taken_during_the_restart_does_not_fail_the_batch(proj_root, spawns, clock,
                                                               monkeypatch):
    """The 2026-12-22 case: the heartbeat finds the lock busy."""
    _file_seven()
    holder = Holder(clock, monkeypatch, release_after=200)
    calls = []

    def restart(cmd, env, log, heartbeat):
        calls.append(cmd)
        holder.take()
        heartbeat()                      # must not raise
        clock.t += 90
        return 0

    rb.serve(P, window=0, run=restart)

    assert len(calls) == 1
    st = _state()
    assert [(r["result"], r["exit_code"]) for r in st["runs"]] == [("ok", 0)]
    assert len([q for q in st["requests"] if q["served_by"]]) == 7


def test_the_pause_grows(proj_root, spawns, clock, monkeypatch):
    holder = Holder(clock, monkeypatch, release_after=400)
    holder.take()
    pauses = []

    def sleep(s):
        if s >= 0.5:                     # the 0.02s spins inside one attempt are not pauses
            pauses.append(s)
        holder.sleep(s)

    monkeypatch.setattr(rb, "_sleep", sleep)
    with rb._locked(P, give_up_at=None):
        pass

    assert pauses[:7] == [1, 2, 4, 8, 16, 30, 30]


def test_dead_holder_is_taken_over_at_once(proj_root, spawns, clock):
    lp = rb._lock_path(P)
    lp.write_text(f"{DEAD_PID}:x", encoding="utf-8")
    os.utime(lp, (clock.t, clock.t))      # fresh: age alone would not break it
    before = clock.t

    assert rb.request(P, agent="a1", task="t")["ok"]

    assert clock.t - before < 1
    assert not lp.exists()
    assert not lp.with_name(lp.name + ".takeover").exists()


def test_takeover_is_left_to_whoever_holds_the_guard(proj_root, clock):
    lp = rb._lock_path(P)
    lp.write_text(f"{DEAD_PID}:x", encoding="utf-8")
    os.utime(lp, (clock.t, clock.t))
    guard = lp.with_name(lp.name + ".takeover")
    guard.write_text("", encoding="utf-8")
    os.utime(guard, (clock.t, clock.t))

    assert rb._break_abandoned(lp) is False
    assert lp.exists()

    clock.t += coord._FILELOCK_STALE + 1       # the guard's owner died too
    rb._break_abandoned(lp)
    assert rb._break_abandoned(lp) is True
    assert not lp.exists() and not guard.exists()


def test_real_build_error_still_fails(proj_root, spawns, clock, monkeypatch):
    _file_seven()
    holder = Holder(clock, monkeypatch, release_after=100)
    holder.take()

    rb.serve(P, window=0, run=FakeRestart(clock, codes=(rb.EXIT_BUILD_FAILED,)))

    st = _state()
    assert [(r["result"], r["exit_code"]) for r in st["runs"]] == [("failed", 1)]
    res = rb.wait(P, agent="a3", seconds=0)
    assert res["ok"] is False and res["result"] == "failed"


def test_wait_keeps_its_time_limit_and_the_request(proj_root, spawns, clock, monkeypatch):
    assert rb.request(P, agent="a1", task="t")["ok"]
    holder = Holder(clock, monkeypatch)
    holder.take()
    before = clock.t

    res = rb.wait(P, agent="a1", seconds=60)

    assert res["still_waiting"] is True and res["done"] is False
    assert res["lock"] == f"waiting for the lock, held by {OTHER_PID}"
    assert 60 <= clock.t - before <= 75
    holder.release()
    assert _state()["requests"][0]["served_by"] is None


def test_status_shows_who_holds_the_lock(proj_root, spawns, clock, monkeypatch):
    assert rb.request(P, agent="a1", task="t")["ok"]
    holder = Holder(clock, monkeypatch)
    holder.take()

    res = rb.status(P)

    assert res["ok"] is True
    assert res["lock"] == f"waiting for the lock, held by {OTHER_PID}"
    assert [q["agent"] for q in res["pending"]] == ["a1"]


def test_request_gives_up_without_filing_when_the_lock_never_frees(proj_root, spawns, clock,
                                                                   monkeypatch):
    holder = Holder(clock, monkeypatch)
    holder.take()
    before = clock.t

    with pytest.raises(rb.BrokerLockBusy, match=f"held by {OTHER_PID}"):
        rb.request(P, agent="a1", task="t")

    assert rb.LOCK_PATIENCE <= clock.t - before < 120
    assert not rb._state_path(P).exists()


def test_runner_kept_waiting_past_the_stale_limit_still_counts_as_alive(proj_root, clock):
    runner = {"pid": os.getpid(), "state": "running", "heartbeat_at": clock.t}
    clock.t += rb.RUNNER_HUNG + 60                  # mid-run: see test_rebuild_takeover.py
    assert rb._runner_alive(runner, P) is False
    rb._touch_beat(P)
    assert rb._runner_alive(runner, P) is True


def test_run_command_survives_a_failing_heartbeat(tmp_path):
    def boom(*_):
        raise coord.LeaseUnavailable("busy")

    code = rb.run_command([sys.executable, "-c", "raise SystemExit(3)"], dict(os.environ),
                          tmp_path / "run.log", boom)

    assert code == 3
