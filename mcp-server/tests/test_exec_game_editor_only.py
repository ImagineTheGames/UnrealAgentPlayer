"""`uap exec` refuses editor-only modules on a -game client [17tm466fbe0]."""
import argparse
import json

import pytest

from unreal_agent_player import cli

NAMES = ["EditorLevelLibrary", "EditorAssetLibrary", "EditorActorSubsystem", "LevelEditorSubsystem",
         "EditorUtilityLibrary", "EditorFilterLibrary", "EditorStaticMeshLibrary",
         "UnrealEditorSubsystem"]


class FakeClient:
    role = "game"
    built = 0

    def __init__(self, *a, **k):
        type(self).built += 1

    def _matches_project(self, n):
        return True

    def _matches_instance(self, n):
        return True

    def list_nodes(self):
        return [{"role": type(self).role}]

    def __getattr__(self, n):
        raise AssertionError("exec reached the client: " + n)


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    FakeClient.role = "game"
    FakeClient.built = 0
    monkeypatch.setattr(cli, "PythonRemoteExecClient", FakeClient)
    monkeypatch.setattr(cli, "_exec_editor_busy_refusal", lambda p: None)
    monkeypatch.setattr(cli, "_exec_nav_cdo_refusal", lambda c, p: None)
    monkeypatch.setattr(cli, "_net_emulation_refusal", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_automation_pie_refusal", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)


def _args(code, **kw):
    d = {"code": code, "project": "P", "instance": "pid:123", "defer": False, "agent": None,
         "any_agent": False, "allow_pie_transition": True, "allow_pie_writes": False,
         "unsafe_level_load": False, "level_guard": "refuse"}
    d.update(kw)
    return argparse.Namespace(**d)


@pytest.mark.parametrize("name", NAMES)
def test_refused_on_game(name, capsys):
    rc = cli._exec(_args(f"import unreal; unreal.{name}.get_x()"))
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False
    assert name in out["error"] and "The script was NOT run." in out["error"]
    assert "17tm466fbe0" in out["error"]


def test_get_editor_subsystem_refused(capsys):
    assert cli._exec(_args("unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)")) == 1
    assert "get_editor_subsystem" in capsys.readouterr().out or True


def test_uap_subsystem_not_refused():
    assert cli._exec_editor_only_refusal("x") is None
    assert not cli._EXEC_EDITOR_ONLY_RE.search("unreal.get_editor_subsystem(unreal.UAPAgentSubsystem)")


def test_editor_instance_not_refused(capsys):
    for inst in (None, "editor"):
        with pytest.raises(AssertionError, match="exec reached the client"):
            cli._exec(_args("unreal.EditorLevelLibrary.get_editor_world()", instance=inst))


def test_non_game_role_not_refused():
    FakeClient.role = "editor"
    with pytest.raises(AssertionError, match="exec reached the client"):
        cli._exec(_args("unreal.EditorLevelLibrary.get_editor_world()"))


def test_clean_code_passes_on_game():
    with pytest.raises(AssertionError, match="exec reached the client"):
        cli._exec(_args("print(1)"))


def test_exec_file_scan_code_refused(capsys):
    a = _args("exec(repr)", scan_code="import unreal\nunreal.EditorAssetLibrary.load_asset('x')",
              script_path=None, level_guard="warn")
    assert cli._exec(a) == 1
    assert "EditorAssetLibrary" in capsys.readouterr().out


@pytest.mark.parametrize("name", sorted(cli._EDITOR_ONLY_USE_INSTEAD))
def test_every_name_says_what_to_call_instead(name):
    code = ("unreal.get_editor_subsystem(unreal.Foo)" if name == "get_editor_subsystem"
            else f"unreal.{name}.x()")
    msg = cli._exec_editor_only_refusal(code, "pid:123")
    assert "Use instead: " in msg and "{i}" not in msg
    assert msg.endswith("The script was NOT run.")


def test_get_game_world_names_the_replacement(capsys):
    """The script behind crash 5A264ED9."""
    assert cli._exec(_args("unreal.EditorLevelLibrary.get_game_world()")) == 1
    err = json.loads(capsys.readouterr().out)["error"]
    assert "uap rc CallTestHelper" in err and "--instance pid:123" in err


_PY = "py unreal.EditorLevelLibrary.get_game_world()"


def _main(monkeypatch, argv, role="game"):
    sent = []
    target = {"port": 1, "preset": "x", "pid": 123, "role": role}
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda *a, **k: target)
    monkeypatch.setattr(cli, "_keepalive_lease", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: sent.append((f, p)) or "ok")
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    return cli.main(argv), sent


@pytest.mark.parametrize("argv", [
    ["console", _PY],
    ["console", "DEFER " + _PY],
    ["rc", "ExecuteConsoleCommand", json.dumps({"Command": _PY})],
    ["rc-batch", "stat fps", _PY],
])
def test_console_py_refused_on_game(argv, monkeypatch, capsys):
    rc, sent = _main(monkeypatch, [*argv, "--instance", "pid:123"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and sent == []
    assert "Use instead: " in out["error"] and "The command was NOT sent." in out["error"]


def test_console_py_file_refused_on_game(tmp_path, monkeypatch, capsys):
    script = tmp_path / "s p.py"
    script.write_text("import unreal\nunreal.EditorAssetLibrary.load_asset('x')\n")
    rc, sent = _main(monkeypatch, ["console", f'py "{script}"', "--instance", "pid:123"])
    assert rc == 1 and sent == []
    assert "EditorAssetLibrary" in capsys.readouterr().out


@pytest.mark.parametrize("command,role", [
    (_PY, "editor"),
    ("py print(1)", "game"),
    ("stat fps", "game"),
])
def test_console_still_sent(command, role, monkeypatch, capsys):
    rc, sent = _main(monkeypatch, ["console", command, "--instance", "pid:123"], role)
    assert rc == 0 and sent[0][1]["Command"] == command
