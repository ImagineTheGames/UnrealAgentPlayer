"""A holder BLOCKED in an attended call keeps its lease; an abandoned lease still expires.

17tm466gazq (2026-09-28, the Map_Hub_Maple rename): the call opened a modal dialog, the game thread
froze, nothing heartbeated, the 600 s TTL lapsed and a second agent was granted the frozen editor.
Every probe and pid is faked; no editor is involved.
"""
import os
from typing import ClassVar

import pytest

import unreal_agent_player.coordination as co

PROJ = "demo"
DEAD = 999999


class World:
    now = 1_000_000.0
    rc = True               # Remote Control answers
    process = True          # editor process is up
    dead_pids: ClassVar[set] = set()


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World()
    world.dead_pids = set()
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setenv("UAP_PIE_REAPER", "0")
    monkeypatch.setattr(co, "_now", lambda: world.now)
    monkeypatch.setattr(co, "_pid_alive", lambda pid: pid not in world.dead_pids)
    monkeypatch.setattr(co, "_editor_probe", lambda project: world.process)
    monkeypatch.setattr(co, "_rc_probe", lambda project: world.rc)
    monkeypatch.setattr(co, "_RC_UP_CACHE_SECONDS", 0.0)
    monkeypatch.setattr(co, "_RC_DOWN_CACHE_SECONDS", 0.0)
    return world


def _ask(agent, reason="pie"):
    return co.acquire(PROJ, "exclusive", reason=reason, agent=agent, pid=0, wait=0)


def _holder():
    return (co.status(PROJ)["exclusive"] or {}).get("agent")


def _block(agent):
    """The holder starts a call that opens a modal: in flight, editor frozen."""
    assert _ask(agent)["granted"]
    co.begin_call(PROJ, "exec", agent=agent)


def test_frozen_holder_keeps_its_lease_past_the_ttl(w):
    _block("renamer")
    w.rc = False
    w.now += 700                                    # past the 600 s pie TTL
    r = _ask("prom-obby")
    assert not r["granted"] and r["busy"], r
    assert _holder() == "renamer"


def test_frozen_holder_is_not_evicted_as_unresponsive(w):
    _block("renamer")
    w.rc = False
    for _ in range(20):                             # continuous unreachable readings, > 120 s
        w.now += 10
        assert not _ask("other")["granted"]
    assert _holder() == "renamer"


def test_returning_call_leaves_the_holder_a_fresh_ttl(w):
    _block("renamer")
    w.now += 800                                    # past the TTL, inside the bound
    co.end_call(PROJ)
    w.now += 500
    assert _holder() == "renamer"
    assert co.release(PROJ, agent="renamer")["released"]


def test_abandoned_lease_still_expires(w):
    assert _ask("gone")["granted"]
    w.now += 601
    assert _ask("next")["granted"]


def test_killed_call_gives_no_protection(w):
    _block("killed")
    w.dead_pids.add(os.getpid())
    w.now += 601
    assert _ask("next")["granted"]


def test_protection_is_bounded(w):
    _block("stuck")
    w.now += co.BLOCKED_HOLD_MAX + 1
    assert _ask("next")["granted"]
    co.end_call(PROJ)
    assert _holder() == "next"


def test_another_agents_call_does_not_protect_the_holder(w):
    assert _ask("gone")["granted"]
    co.begin_call(PROJ, "status", agent="bystander")
    w.now += 601
    assert _ask("next")["granted"]


def test_lapsed_lease_on_a_frozen_editor_is_refused_not_handed_over(w):
    """The call already timed out and the agent is waiting on the human: the TTL lapses, but a
    second agent still must not be given the frozen editor -- even on its very first probe."""
    assert _ask("renamer")["granted"]
    w.rc = False
    w.now += 601
    r = _ask("prom-obby")
    assert not r["granted"] and r["busy"] and r["editor_not_answering"], r
    assert _holder() is None
    assert "blocked_by" not in r and "modal" in r["hint"], r
    w.rc = True                                     # the dialog is answered
    assert _ask("prom-obby")["granted"]


def test_unknown_process_state_does_not_refuse(w):
    w.rc, w.process = False, None
    assert _ask("a")["granted"]


def test_rebuild_is_still_granted_on_a_frozen_editor(w):
    w.rc = False
    assert _ask("rb", "rebuild")["granted"]
