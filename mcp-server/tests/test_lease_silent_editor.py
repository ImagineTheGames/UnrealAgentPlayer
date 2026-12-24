"""A live editor that is silent on Remote Control but still writing its log keeps its lease.

17tm467jc2e: a long stall (load, shader compile) read as a hang and dropped a running play test's
hold. Process gone still loses it. The process list and Remote Control are faked; the log is a real
file read by the real `editor_log_age`.
"""
import os
import time

import pytest

import unreal_agent_player.coordination as co

PROJ = "demo"


@pytest.fixture
def editor(tmp_path, monkeypatch):
    """A fake live editor of project `demo` with a real log file on disk."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "1")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setenv("UAP_PIE_REAPER", "0")
    log = tmp_path / "Demo" / "Saved" / "Logs" / "Demo.log"
    log.parent.mkdir(parents=True)
    log.write_text("LogInit: up")
    state = {"running": True, "log": log,
             "cmdline": f'UnrealEditor.exe "{tmp_path / "Demo" / "Demo.uproject"}"'}
    monkeypatch.setattr(co, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(co, "_editor_probe", lambda project: state["running"])
    monkeypatch.setattr(co, "_rc_probe", lambda project: True)
    monkeypatch.setattr(co, "_log_probe", co.editor_log_age)   # undo conftest's stub
    monkeypatch.setattr(co, "_enumerate_editors", lambda: (
        [{"pid": 1, "exe": "UnrealEditor.exe", "cmdline": state["cmdline"]}]
        if state["running"] else []))
    return state


def _quiet_for(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then))


def _hold():
    assert co.acquire(PROJ, "exclusive", reason="pie", agent="holder", pid=0, wait=0)["granted"]


def _silent_past_the_grace(monkeypatch, silent_for=300):
    """Hold a pie lease, then make Remote Control silent long enough to be evicted on that alone."""
    _hold()
    monkeypatch.setattr(co, "_rc_probe", lambda project: False)
    co._RC_CACHE.clear()
    state = co._load(PROJ)
    now = time.time()
    state.update(rc_down_since=now - silent_for, rc_down_last=now - 10, rc_down_count=5)
    co._save(PROJ, state)
    co.acquire(PROJ, "exclusive", reason="relaunch", agent="restart", pid=0, wait=0)
    return co.status(PROJ)


def test_silent_editor_with_a_moving_log_keeps_the_hold(editor, monkeypatch):
    st = _silent_past_the_grace(monkeypatch)
    assert st["exclusive"]["agent"] == "holder", st
    assert st["last_eviction"] is None


def test_silent_editor_with_a_quiet_log_loses_the_hold(editor, monkeypatch):
    _quiet_for(editor["log"], 600)
    st = _silent_past_the_grace(monkeypatch)
    assert st["last_eviction"]["why"] == co.EVICT_EDITOR_UNRESPONSIVE, st


def test_a_moving_log_keeps_the_hold_only_up_to_the_cap(editor, monkeypatch):
    """A hung editor can go on writing its log, and its holder's calls renew the TTL."""
    st = _silent_past_the_grace(monkeypatch, silent_for=co.BUSY_HOLD_MAX + 1)
    assert st["exclusive"]["agent"] == "restart", st      # the queued relaunch got it
    assert st["last_eviction"]["agent"] == "holder"
    assert st["last_eviction"]["why"] == co.EVICT_EDITOR_UNRESPONSIVE


def test_gone_process_loses_the_hold_even_with_a_fresh_log(editor):
    _hold()
    editor["running"] = False
    st = co.status(PROJ)
    assert st["exclusive"] is None
    assert st["last_eviction"]["why"] == co.EVICT_EDITOR_NOT_RUNNING


def test_log_age_reads_abslog_over_the_default(editor, tmp_path):
    _quiet_for(editor["log"], 600)
    other = tmp_path / "run.log"
    other.write_text("x")
    editor["cmdline"] += f' -abslog="{other}"'
    assert co.editor_log_age(PROJ) < 30


def test_another_instances_log_does_not_count(editor):
    _quiet_for(editor["log"], 600)
    editor["log"].with_name("Demo_2.log").write_text("headless run")
    assert co.editor_log_age(PROJ) > 500


def test_no_log_or_other_project_is_unknown(editor):
    assert co.editor_log_age("someoneelse") is None
    editor["log"].unlink()
    assert co.editor_log_age(PROJ) is None


def test_zero_window_turns_the_check_off(editor, monkeypatch):
    monkeypatch.setenv("UAP_LOG_MOVING_SECONDS", "0")
    st = _silent_past_the_grace(monkeypatch)
    assert st["last_eviction"]["why"] == co.EVICT_EDITOR_UNRESPONSIVE, st
