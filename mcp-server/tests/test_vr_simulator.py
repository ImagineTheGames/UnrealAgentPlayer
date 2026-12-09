"""`uap pie start --mode vr` closes the Meta XR Simulator it caused, on `pie stop` (17tm467dex0).

Incident 2026-12-08: a VR-mode PIE test left MetaXRSimulator + synth_env_server + local_sharing_server
running ~23 h. These pin the ownership rules: only pids that appeared AFTER the start are closed,
by pid, and never one that predates the start, another owner registered, or another lease holder
may be using.
"""
import json

import pytest

from unreal_agent_player import launch_registry as reg
from unreal_agent_player import vr_simulator as vs

T = 639000000000000000


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("SOVR_LAUNCH_REGISTRY", str(tmp_path / "launched"))
    for k in ("SOVR_JOB_ID", "UAP_AGENT", "UAP_AGENT_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(reg, "_pid_start_ticks", lambda pid: T + pid)


class Procs:
    def __init__(self, procs):
        self.procs = list(procs)

    def __call__(self):
        return list(self.procs)


def _term_log():
    log = []

    def term(pid, ticks):
        log.append(pid)
        return "closed"
    return log, term


def test_new_pids_ignores_preexisting_and_catches_reused():
    assert vs.new_pids({1: 100, 2: 200}, {1: 100, 2: 999_999_999, 3: 300}) == [2, 3]


def test_snapshot_only_tool_names():
    p = Procs([(10, "MetaXRSimulator.exe"), (11, "synth_env_server.exe"), (12, "UnrealEditor.exe"),
               (13, "SchoolsOut.exe"), (14, "local_sharing_server.exe")])
    assert sorted(vs.tool_snapshot(p)) == [10, 11, 14]


def test_start_stop_closes_only_what_the_start_caused(tmp_path):
    before = Procs([(10, "MetaXRSimulator.exe"), (50, "UnrealEditor.exe")])    # already running: not ours
    assert vs.begin("pbw", "agentA", enumerate_fn=before)["already_running"] == [10]
    after = Procs([(10, "MetaXRSimulator.exe"), (50, "UnrealEditor.exe"), (20, "MetaXRSimulator.exe"),
                   (21, "synth_env_server.exe"), (22, "local_sharing_server.exe")])
    assert vs.record("pbw", enumerate_fn=after) == [20, 21, 22]
    entries = sorted(json.loads(f.read_text())["pid"] for f in (tmp_path / "launched").glob("tool-*.json"))
    assert entries == [20, 21, 22]
    log, term = _term_log()
    out = vs.end("pbw", other_holders=lambda: ["agentA"], enumerate_fn=after, terminate_fn=term)
    assert sorted(out["closed"]) == [20, 21, 22] and log.count(10) == 0 and 50 not in log
    assert not list((tmp_path / "launched").glob("tool-*.json"))       # registry entries removed
    assert not vs.state_path("pbw").exists()


def test_no_vr_start_on_record_is_a_noop():
    log, term = _term_log()
    assert vs.end("pbw", enumerate_fn=Procs([(20, "MetaXRSimulator.exe")]), terminate_fn=term) == {}
    assert log == []


def test_other_lease_holder_keeps_simulator(tmp_path):
    vs.begin("pbw", "agentA", enumerate_fn=Procs([]))
    after = Procs([(20, "MetaXRSimulator.exe")])
    log, term = _term_log()
    out = vs.end("pbw", other_holders=lambda: ["agentB"], enumerate_fn=after, terminate_fn=term)
    assert log == [] and "another lease holder" in out["kept"]
    assert vs.state_path("pbw").exists()          # kept: a later stop can still close it


def test_unreadable_lease_state_keeps_simulator():
    vs.begin("pbw", "agentA", enumerate_fn=Procs([]))
    log, term = _term_log()

    def boom():
        raise RuntimeError("lease unreadable")
    out = vs.end("pbw", other_holders=boom, enumerate_fn=Procs([(20, "MetaXRSimulator.exe")]), terminate_fn=term)
    assert log == [] and "kept" in out


def test_pid_registered_by_another_owner_is_skipped(tmp_path):
    vs.begin("pbw", "agentA", enumerate_fn=Procs([]))
    vs.register_tool(20, T + 20, "job-9", "job")        # a verify job claimed this simulator
    after = Procs([(20, "MetaXRSimulator.exe"), (21, "synth_env_server.exe")])
    log, term = _term_log()
    out = vs.end("pbw", other_holders=list, enumerate_fn=after, terminate_fn=term)
    assert log == [21] and out["skipped"][0]["pid"] == 20
    assert len(list((tmp_path / "launched").glob("tool-*.json"))) == 1   # job-9 entry untouched


def test_terminate_refuses_reused_pid(monkeypatch):
    monkeypatch.setattr(vs.os, "name", "nt")
    monkeypatch.setattr(reg, "_pid_start_ticks", lambda pid: T + 5_000_000_000)
    assert vs._terminate(7, T) == "pid-reused"


def test_failure_never_raises(monkeypatch):
    def boom():
        raise OSError("no toolhelp")
    assert vs.begin("pbw", "a", enumerate_fn=boom)["ok"] is False
    assert vs.record("pbw", enumerate_fn=boom) == []
