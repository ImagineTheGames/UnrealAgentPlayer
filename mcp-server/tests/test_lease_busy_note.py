"""A refused/parked acquire behind another agent's exclusive lease must say the editor is reserved,
not unreachable, and a lease-guarded verb must wait behind the same holder. [17tm466fyvy]"""
import pytest

import unreal_agent_player.coordination as co


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_EDITOR_LIVENESS", "0")
    monkeypatch.setenv("UAP_GAME_CLIENT_PROBE", "0")
    monkeypatch.setenv("UAP_PIE_REAPER", "0")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(co, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(co, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(co, "_rc_probe", lambda project: True)


def _hold():
    assert co.acquire("demo", "exclusive", reason="pie", agent="A", pid=0, wait=0)["granted"]


def test_timed_out_shared_acquire_says_editor_reserved_not_unreachable():
    _hold()
    r = co.acquire("demo", "shared", reason="read", agent="B", wait=0.2)
    assert r["busy"] and r["queue_position"] == 1
    assert r["blocked_by"] == "A" and r["editor_reachable"] is True
    assert "NOT unreachable" in r["lease_hint"] and "exec" in r["lease_hint"]


def test_parked_shared_acquire_carries_same_note():
    _hold()
    r = co.acquire("demo", "shared", reason="read", agent="B", wait=30, max_block=0.1)
    assert r["still_waiting"] and r["blocked_by"] == "A" and r["editor_reachable"] is True


def test_exec_style_guard_blocks_behind_same_exclusive_holder():
    _hold()
    r = co.wait_if_blocked("demo", agent="B", wait=0.2)
    assert r["blocked"] and r["holder"]["agent"] == "A"
    assert co.wait_if_blocked("demo", agent="A", wait=0.2)["blocked"] is False


def test_no_note_when_nobody_else_holds_exclusive():
    r = co.acquire("demo", "shared", reason="read", agent="B", wait=0.1)
    assert r["granted"] and "lease_hint" not in r
