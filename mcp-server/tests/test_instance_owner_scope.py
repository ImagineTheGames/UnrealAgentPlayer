"""--instance <name> is exact and scoped to the calling agent (ClickUp 17tm466zeq0)."""
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player import instance_scope as scope
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.transport import PythonRemoteExecClient

PROJ = "E:/p/SchoolsOut.uproject"


def _game(pid, name, port):
    return {"node": f"n{pid}", "pid": pid, "role": "game", "project": PROJ,
            "cmdline": f"UnrealEditor.exe SchoolsOut.uproject -game -UAPRCPort={port} "
                       f"-DevAuthToolName={name}"}


MINE = _game(100, "Context_1", 30101)
OTHER = _game(200, "w3", 30111)


def _register(tmp, pid, owner, kind="agent", start=0):
    (tmp / f"pc-{pid}.json").write_text(json.dumps(
        {"pid": pid, "owner": owner, "ownerKind": kind, "pidStart": start,
         "started": "2026-12-20T00:00:00.0000000Z"}), encoding="utf-8")


@pytest.fixture
def reg(tmp_path, monkeypatch):
    monkeypatch.setenv("SOVR_LAUNCH_REGISTRY", str(tmp_path))
    return tmp_path


def _nodes(monkeypatch, *nodes):
    class Fake(PythonRemoteExecClient):
        def list_nodes(self):
            return list(nodes)
    monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)


def test_name_is_exact_never_prefix_or_substring():
    assert scope.name_matches("Context_1", MINE["cmdline"])
    assert scope.name_matches("context_1", MINE["cmdline"])
    assert not scope.name_matches("Context_1", _game(1, "Context_10", 1)["cmdline"])
    assert not scope.name_matches("Context", MINE["cmdline"])
    assert not scope.name_matches("SchoolsOut", MINE["cmdline"])
    assert not scope.name_matches("Context_1", "UnrealEditor.exe C:/Context_1/x.uproject -game")


def test_context_1_does_not_resolve_to_context_10(monkeypatch, reg):
    _nodes(monkeypatch, _game(1, "Context_10", 30110))
    with pytest.raises(AgentError) as e:
        cli._resolve_instance_target("Context_1", "SchoolsOut", "me")
    assert e.value.code == ErrorCode.INSTANCE_NOT_FOUND


def test_other_agents_client_is_refused(monkeypatch, reg):
    _register(reg, 100, "agent-b")
    _nodes(monkeypatch, MINE)
    with pytest.raises(AgentError) as e:
        cli._resolve_instance_target("Context_1", "SchoolsOut", "agent-a")
    msg = str(e.value)
    assert "agent-b" in msg and "--any-agent" in msg and "pid:100" in msg


def test_own_client_resolves(monkeypatch, reg):
    _register(reg, 100, "Agent-A")
    _nodes(monkeypatch, MINE)
    t = cli._resolve_instance_target("Context_1", "SchoolsOut", "agent-a")
    assert t["pid"] == 100 and t["port"] == 30101


def test_any_agent_overrides(monkeypatch, reg):
    _register(reg, 100, "agent-b")
    _nodes(monkeypatch, MINE)
    assert cli._resolve_instance_target("Context_1", "SchoolsOut", "agent-a", True)["pid"] == 100


def test_tokenless_caller_cannot_take_an_agent_owned_client(monkeypatch, reg):
    _register(reg, 100, "agent-b")
    _nodes(monkeypatch, MINE)
    with pytest.raises(AgentError):
        cli._resolve_instance_target("Context_1", "SchoolsOut", "")


def test_unregistered_and_job_launched_clients_stay_reachable(monkeypatch, reg):
    _nodes(monkeypatch, MINE)
    assert cli._resolve_instance_target("Context_1", "SchoolsOut", "a")["pid"] == 100
    _register(reg, 100, "job-9", kind="job")
    assert cli._resolve_instance_target("Context_1", "SchoolsOut", "a")["pid"] == 100


def test_pid_selector_is_explicit_and_not_ownership_gated(monkeypatch, reg):
    _register(reg, 100, "agent-b")
    _nodes(monkeypatch, MINE)
    assert cli._resolve_instance_target("pid:100", "SchoolsOut", "agent-a")["pid"] == 100


def test_reused_pid_registry_entry_is_ignored(reg, monkeypatch):
    _register(reg, 100, "agent-b", start=111)
    monkeypatch.setattr(scope._reg, "_pid_start_ticks", lambda pid: 999_999_999_999)
    assert scope.registered_owner(100) is None


def test_exec_path_select_node_refuses_foreign_client(monkeypatch, reg):
    _register(reg, 200, "agent-b")
    by = {OTHER["node"]: OTHER}
    c = PythonRemoteExecClient(node_instance="w3", agent="agent-a")
    monkeypatch.setattr(c, "_probe_node", lambda _m, _d, n: dict(by[n]))
    with pytest.raises(AgentError) as e:
        c._select_node(None, None, [OTHER["node"]])
    assert "agent-b" in str(e.value)
    ok = PythonRemoteExecClient(node_instance="w3", agent="agent-a", any_agent=True)
    monkeypatch.setattr(ok, "_probe_node", lambda _m, _d, n: dict(by[n]))
    assert ok._select_node(None, None, [OTHER["node"]]) == OTHER["node"]


def test_packaged_name_selector_is_exact():
    from unreal_agent_player.packaged_scan import select_packaged
    rows = [{"pid": 1, "port": 1, "cmdline": "x -DevAuthToolName=Context_10"}]
    assert select_packaged(rows, "Context_1") == []
    assert select_packaged(rows, "Context_10") == rows


def test_any_agent_flag_parses():
    assert cli.build_parser().parse_args(["status", "--any-agent"]).any_agent is True
