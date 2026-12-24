"""`lease wait` must BLOCK for the seconds asked, keep FIFO order, and say where it stands.

Regression: after `lease acquire --wait N --max-block M` the original budget N was the only
budget `lease wait --seconds S` honoured. With less than S left (or none) it returned `busy` at
once, and once the budget was gone the queue entry was dropped, so every later `lease wait`
answered `not_queued` instantly. Agents spun, each retry re-queueing at the BACK.
"""
import threading
import time
import types

import pytest

import unreal_agent_player.coordination as co
from tests._rebuild_fakes import Clock
from unreal_agent_player.cli import main


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_RC_PORT", "1")
    monkeypatch.setenv("UAP_EDITOR_LIVENESS", "0")
    monkeypatch.setenv("UAP_GAME_CLIENT_PROBE", "0")
    monkeypatch.setenv("UAP_PIE_REAPER", "0")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.delenv("UAP_MAX_BLOCK", raising=False)
    monkeypatch.setattr(co, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(co, "_pid_alive", lambda pid: True)


def _hold(agent="A"):
    assert co.acquire("demo", "exclusive", reason="pie", agent=agent, pid=0, wait=0)["granted"]


def test_wait_turn_blocks_full_seconds_when_original_budget_is_spent(monkeypatch):
    # Virtual time: only coordination's own sleeps move the clock, so a slow machine cannot spend
    # the budget between two steps (ClickUp 17tm467j339).
    clock = Clock(time.time())
    monkeypatch.setattr(co, "_now", clock.now)
    monkeypatch.setattr(co, "time", types.SimpleNamespace(time=clock.now, sleep=clock.sleep))
    _hold()
    # --wait 1.1 with --max-block 1.0: only 0.1s of budget is left for the 1.5s resume.
    r = co.acquire("demo", "exclusive", reason="pie", agent="B", wait=1.1, max_block=1.0)
    assert r["still_waiting"] and r["position"] == 1
    t0 = clock.now()
    r = co.wait_turn("demo", agent="B", seconds=1.5)
    assert clock.now() - t0 >= 1.45, "wait_turn returned early instead of blocking"
    assert r["busy"] and r["still_waiting"] and r["position"] == 1


def test_lease_wait_after_wait_budget_expired_requeues_and_blocks_not_instant_busy():
    _hold()
    r = co.acquire("demo", "exclusive", reason="pie", agent="B", wait=0.2, max_block=0.2)
    assert r["busy"] and not r.get("still_waiting")          # budget spent, queue entry dropped
    t0 = time.time()
    r = co.wait_turn("demo", agent="B", seconds=0.5)
    assert time.time() - t0 >= 0.45
    assert not r.get("not_queued"), "instant not_queued is the spin bug"
    assert r.get("requeued") and r["still_waiting"]


def test_fifo_order_kept_across_parked_waits_and_grant_goes_to_head():
    _hold()
    co.acquire("demo", "exclusive", reason="pie", agent="B", wait=30, max_block=0.1)
    co.acquire("demo", "exclusive", reason="pie", agent="C", wait=30, max_block=0.1)
    # B resumes repeatedly; its place must never move behind C.
    for _ in range(3):
        assert co.wait_turn("demo", agent="B", seconds=0.1)["position"] == 1
    assert co.wait_turn("demo", agent="C", seconds=0.1)["position"] == 2

    def release_soon():
        time.sleep(0.4)
        co.release("demo", agent="A")
    threading.Thread(target=release_soon).start()
    # C blocks too, but only B (head) may be granted.
    rc = co.wait_turn("demo", agent="C", seconds=1.0)
    assert not rc.get("granted"), "C overtook B"
    assert co.wait_turn("demo", agent="B", seconds=1.0)["granted"]


def test_progress_is_silent_by_default(capsys, monkeypatch):
    """Any stderr line is a terminating NativeCommandError for a PowerShell 5.1 caller doing
    `uap lease acquire ... 2>&1` under EAP Stop (it killed Restart-Editor.ps1 in the queue)."""
    monkeypatch.setenv("UAP_LEASE_PROGRESS", "")
    monkeypatch.setattr(co, "_POSITION_NOTE_EVERY", 0.0)
    monkeypatch.setattr(co.sys.stderr, "isatty", lambda: False, raising=False)
    _hold()
    co.acquire("demo", "exclusive", reason="pie", agent="B", wait=2.0)
    assert capsys.readouterr().err == ""


def test_progress_line_is_opt_in_via_env(capsys, monkeypatch):
    monkeypatch.setenv("UAP_LEASE_PROGRESS", "1")
    monkeypatch.setattr(co, "_POSITION_NOTE_EVERY", 0.0)
    _hold()
    co.acquire("demo", "exclusive", reason="pie", agent="B", wait=2.0)
    err = capsys.readouterr().err
    assert "WAITING (not held) agent=B" in err and "held by A" in err and "position 1/1" in err


def test_progress_flag_on_the_cli(capsys, monkeypatch):
    monkeypatch.setenv("UAP_LEASE_PROGRESS", "")
    monkeypatch.setattr(co, "_POSITION_NOTE_EVERY", 0.0)
    _hold()
    main(["lease", "acquire", "exclusive", "--reason", "pie", "--agent", "B",
          "--project", "demo", "--wait", "2.0"])
    assert capsys.readouterr().err == ""
    main(["lease", "acquire", "exclusive", "--reason", "pie", "--agent", "B",
          "--project", "demo", "--wait", "2.0", "--progress"])
    assert "position 1/1" in capsys.readouterr().err


def test_cli_lease_wait_accepts_wait_alias(capsys):
    _hold()
    co.acquire("demo", "exclusive", reason="pie", agent="B", wait=30, max_block=0.1)
    t0 = time.time()
    rc = main(["lease", "wait", "--agent", "B", "--project", "demo", "--wait", "0.5"])
    assert time.time() - t0 >= 0.45
    assert rc == 1
    assert '"still_waiting": true' in capsys.readouterr().out


def test_waiting_answer_names_callers_token_never_the_holders():
    """A waiting caller is WAITING, and its resume hint carries ITS token, not the holder's."""
    _hold("dx-batch")
    r = co.acquire("demo", "exclusive", reason="pie", agent="melee-pie", wait=5, max_block=0.1)
    assert r["state"] == "WAITING" and not r["held"]
    assert r["holder"]["agent"] == "dx-batch"
    assert r["resume"] == "uap lease wait --agent melee-pie"
    assert "dx-batch" not in r["resume"]


def test_brief_waiting_is_not_held_and_resume_is_callers(capsys, monkeypatch):
    _hold("dx-batch")
    monkeypatch.setenv("UAP_OUTPUT", "brief")
    main(["lease", "acquire", "exclusive", "--reason", "pie", "--agent", "melee-pie",
          "--project", "demo", "--wait", "5", "--max-block", "0.1"])
    out = capsys.readouterr().out
    assert '"state":"WAITING"' in out and '"held":false' in out
    assert "uap lease wait --agent melee-pie" in out
    assert "wait --agent dx-batch" not in out


def test_grant_states_hold_ttl_and_how_to_keep_it():
    r = co.acquire("demo", "exclusive", reason="pie", agent="melee-pie", pid=0, wait=0)
    assert r["granted"] and r["state"] == "HELD"
    assert r["ttl_seconds"] == 600
    assert "10 min" in r["ttl_note"] and "LAST uap call" in r["ttl_note"]
    assert "lease heartbeat --agent melee-pie" in r["ttl_note"]


def test_progress_line_says_waiting_not_held_for_the_caller(capsys, monkeypatch):
    _hold("dx-batch")
    monkeypatch.setattr(co, "_POSITION_NOTE_EVERY", 0.0)
    main(["lease", "acquire", "exclusive", "--reason", "pie", "--agent", "melee-pie",
          "--project", "demo", "--wait", "2.0", "--progress"])
    err = capsys.readouterr().err
    assert "WAITING (not held) agent=melee-pie" in err and "held by dx-batch" in err
