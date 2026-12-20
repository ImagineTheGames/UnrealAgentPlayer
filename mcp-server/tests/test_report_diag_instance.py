"""`report diag --instance` must measure THAT process, never the editor (ClickUp 17tm466v5z2)."""
import json

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _editor_stub(monkeypatch, world="Map_Boot"):
    seen = {}

    class _Client:
        def __init__(self, node_project_substr=None, node_instance=None, **kw):
            seen["instance"] = node_instance
            seen["kw"] = kw

        def eval_quiet(self, code):
            return json.dumps({"plugin_version": "0.0.1", "world": world, "is_in_pie": False,
                               "unit": "", "fps": "FPS: 60.0", "rhi": ""})

    monkeypatch.setattr(cli, "PythonRemoteExecClient", _Client)
    return seen


def _start(tmp_path, monkeypatch, capsys, agent=None):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    assert cli.main(["report", "start", "t"] + (["--agent", agent] if agent else [])) == 0
    capsys.readouterr()


def test_game_instance_reports_the_games_world_not_the_editors(tmp_path, monkeypatch, capsys):
    _editor_stub(monkeypatch, "Map_Boot")
    _start(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda sel, proj, *a: {
        "port": 30111, "preset": "UAP_RuntimePreset", "pid": 4242, "role": "game"})
    calls = []

    def fake_rc(func, params, project=None):
        calls.append((func, cli._RC_TARGET[0]["port"]))
        if func == "GetPluginVersion":
            return "0.0.1"
        if func == "ListClients":
            return json.dumps({"ok": True, "clients": [{"client": 0, "world": "L_DevTest",
                                                          "default": True}]})
        if func == "GetStatGroupText":
            return "FPS: 144.0" if params["GroupName"] == "fps" else ""
        raise AssertionError(func)

    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    assert cli.main(["report", "diag", "--instance", "Context_2"]) == 0
    body = _out(capsys)
    assert body["env"]["world"] == "L_DevTest"
    assert body["perf"]["fps"] == 144.0
    assert body["env"]["target"] == {"instance": "Context_2", "pid": 4242, "process": "game"}
    assert {p for _, p in calls} == {30111}
    assert cli._RC_TARGET[0] is None


def test_game_without_stat_route_says_so_instead_of_editor_perf(tmp_path, monkeypatch, capsys):
    _editor_stub(monkeypatch)
    _start(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda sel, proj, *a: {
        "port": 30111, "preset": "UAP_RuntimePreset", "pid": 7, "role": "game"})

    def fake_rc(func, params, project=None):
        if func == "GetStatGroupText":
            raise AgentError(ErrorCode.INSTANCE_NOT_FOUND, "no such function")
        if func == "ListClients":
            return json.dumps({"ok": True, "clients": [{"world": "L_DevTest", "default": True}]})
        return "0.0.1"

    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    assert cli.main(["report", "diag", "--instance", "pid:7"]) == 0
    body = _out(capsys)
    assert body["env"]["world"] == "L_DevTest"
    assert "fps" not in body["perf"]
    assert "no perf was recorded" in body["perf_unavailable"]


def test_unknown_instance_is_refused_and_never_falls_back_to_editor(tmp_path, monkeypatch, capsys):
    _editor_stub(monkeypatch)
    _start(tmp_path, monkeypatch, capsys)

    def refuse(sel, proj, *a):
        raise AgentError(ErrorCode.INSTANCE_NOT_FOUND,
                         f"--instance {sel!r} matches no running Unreal process of this project.")

    monkeypatch.setattr(cli, "_resolve_instance_target", refuse)
    assert cli.main(["report", "diag", "--instance", "Nope"]) == 1
    body = _out(capsys)
    assert body["ok"] is False
    assert "matches no running Unreal process" in json.dumps(body)


def test_editor_pid_instance_pins_the_exec_node(tmp_path, monkeypatch, capsys):
    seen = _editor_stub(monkeypatch, "Map_Boot")
    _start(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda sel, proj, *a: {
        "port": 30010, "preset": "x", "pid": 99, "role": "editor"})
    assert cli.main(["report", "diag", "--instance", "pid:99"]) == 0
    body = _out(capsys)
    assert seen["instance"] == "pid:99"
    assert body["env"]["target"]["process"] == "editor"


def test_no_instance_still_targets_editor_and_records_it(tmp_path, monkeypatch, capsys):
    _editor_stub(monkeypatch)
    _start(tmp_path, monkeypatch, capsys)
    assert cli.main(["report", "diag"]) == 0
    assert _out(capsys)["env"]["target"] == {"instance": "editor", "process": "editor"}


# Real resolver, NOT stubbed: the agent token and --any-agent must reach its owner filter
# (the lambda stubs above swallow extra args, so they cannot catch a dropped token).
def _real_resolver_setup(tmp_path, monkeypatch, capsys):
    from unreal_agent_player.transport import PythonRemoteExecClient
    proj = "E:/p/SchoolsOut.uproject"
    node = {"node": "n200", "pid": 200, "role": "game", "project": proj,
            "cmdline": "UnrealEditor.exe SchoolsOut.uproject -game -UAPRCPort=30111 "
                       "-DevAuthToolName=w3"}

    class Fake(PythonRemoteExecClient):
        def list_nodes(self):
            return [dict(node)]

    monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "pc-200.json").write_text(json.dumps(
        {"pid": 200, "owner": "agent-b", "ownerKind": "agent", "pidStart": 0,
         "started": "2026-12-20T00:00:00.0000000Z"}), encoding="utf-8")
    monkeypatch.setenv("SOVR_LAUNCH_REGISTRY", str(reg))
    _start(tmp_path, monkeypatch, capsys, "agent-a")

    def fake_rc(func, params, project=None):
        if func == "ListClients":
            return json.dumps({"ok": True, "clients": [{"world": "L_DevTest", "default": True}]})
        if func == "GetStatGroupText":
            return "FPS: 144.0" if params["GroupName"] == "fps" else ""
        return "0.0.1"

    monkeypatch.setattr(cli, "_rc_call", fake_rc)


def test_diag_instance_refuses_another_agents_client(tmp_path, monkeypatch, capsys):
    _real_resolver_setup(tmp_path, monkeypatch, capsys)
    assert cli.main(["report", "diag", "--instance", "w3", "--agent", "agent-a"]) == 1
    out = json.dumps(_out(capsys))
    assert "agent-b" in out and "--any-agent" in out


def test_diag_instance_any_agent_reaches_it(tmp_path, monkeypatch, capsys):
    _real_resolver_setup(tmp_path, monkeypatch, capsys)
    assert cli.main(["report", "diag", "--instance", "w3", "--agent", "agent-a",
                     "--any-agent"]) == 0
    assert _out(capsys)["env"]["world"] == "L_DevTest"


def test_diag_editor_instance_passes_token_to_exec_client(tmp_path, monkeypatch, capsys):
    seen = _editor_stub(monkeypatch)
    _start(tmp_path, monkeypatch, capsys, "agent-a")
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda sel, proj, *a: {
        "port": 30010, "preset": "x", "pid": 99, "role": "editor"})
    assert cli.main(["report", "diag", "--instance", "pid:99", "--agent", "agent-a",
                     "--any-agent"]) == 0
    assert seen["kw"] == {"agent": "agent-a", "any_agent": True}
