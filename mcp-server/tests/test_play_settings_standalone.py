# ruff: noqa: F811, I001, F401
"""An agent that sets the PIE layout (listen server, N clients) must not leave it behind.

Owner 2026-12-16: an agent left the editor on "listen server, 2 clients". uap now returns the Level
Editor Play settings to Standalone / 1 client when the PIE session ends (`pie stop`), when the
exclusive lease is released, and when a lease expires on a holder that never released it. The
plugin does the write (RestorePIENet: PlayNetMode, PlayNumberOfClients, SaveConfig); these pin that
the CLI asks at each of those points and logs exactly one line when something changed.
"""

import json
import pathlib

import pytest

import unreal_agent_player.coordination as co
from unreal_agent_player import cli
from unreal_agent_player.cli import main
from tests.test_stale_pie_reaper import (
    PBW, _lease_pie, _pie_start, _status, clock, editors)

_CHANGED = {"ok": True, "restored": True, "changed": True, "net_mode": "standalone", "clients": 1,
            "one_process": True, "was_net_mode": "listen", "was_clients": 2}
_NOOP = {"ok": True, "restored": False, "changed": False}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_RC_PORT", "1")
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.delenv("UAP_AGENT_ID", raising=False)


def _stub(monkeypatch, table):
    seen = []

    def fake(func, params, project=None):
        seen.append(func)
        val = table.get(func)
        if val is None:
            raise cli.AgentError(cli.ErrorCode.CONNECTION_FAILED, "no editor")
        return val

    monkeypatch.setattr(cli, "_rc_call", fake)
    monkeypatch.setattr(cli, "_pie_state_for_lease", lambda proj: (False, "stub"))
    return seen


def test_enforce_logs_one_line_when_it_changed_something(monkeypatch, capsys):
    _stub(monkeypatch, {"RestorePIENet": json.dumps(_CHANGED)})
    res = cli._enforce_standalone_net("demo", "lease release")
    assert res["changed"] is True
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "Standalone / 1 client" in err[0] and "listen / 2 clients" in err[0]


def test_enforce_is_silent_when_already_standalone(monkeypatch, capsys):
    _stub(monkeypatch, {"RestorePIENet": json.dumps(_NOOP)})
    cli._enforce_standalone_net("demo", "lease release")
    assert capsys.readouterr().err == ""


def test_enforce_never_raises_without_an_editor(monkeypatch):
    _stub(monkeypatch, {})
    assert cli._enforce_standalone_net("demo", "lease release") is None


def test_pie_stop_logs_the_restore(monkeypatch, capsys):
    _stub(monkeypatch, {"StopPIEEx": json.dumps({"ok": True, "net_restored": _CHANGED}),
                        "IsPIEInProgress": False})
    assert main(["pie", "stop"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out.strip().splitlines()[-1])["net_restored"]["was_clients"] == 2
    assert captured.err.count("play settings restored") == 1


def test_lease_release_restores_before_the_lease_is_freed(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"RestorePIENet": json.dumps(_CHANGED)})
    order = []
    real_release = co.release
    monkeypatch.setattr(co, "release",
                        lambda *a, **k: (order.append(("release", list(seen))), real_release(*a, **k))[1])
    assert main(["lease", "acquire", "exclusive", "--agent", "A", "--project", "demo",
                 "--wait", "0"]) == 0
    capsys.readouterr()
    assert main(["lease", "release", "--agent", "A", "--project", "demo"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["play_settings"]["was_clients"] == 2
    assert order[0][1].count("RestorePIENet") == 1      # already asked when the release ran


def test_lease_release_by_a_non_holder_leaves_the_layout_alone(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"RestorePIENet": json.dumps(_CHANGED)})
    assert main(["lease", "acquire", "exclusive", "--agent", "A", "--project", "demo",
                 "--wait", "0"]) == 0
    assert main(["lease", "release", "--agent", "B", "--project", "demo"]) == 0
    assert "RestorePIENet" not in seen


def _with_net_calls(monkeypatch):
    """Wrap the reaper suite's fake editors so RestorePIENet is answered and counted."""
    calls = []
    inner = cli._rc_call

    def rc(func, params, project=None):
        if func == "RestorePIENet":
            calls.append(project)
            return json.dumps(_CHANGED)
        return inner(func, params, project)

    monkeypatch.setattr(cli, "_rc_call", rc)
    return calls


def test_ttl_expiry_with_no_pie_normalises_the_layout(monkeypatch, capsys, clock, editors):
    """The holder started PIE, vanished, and its lease aged out: the reaper stops PIE and the
    layout goes back too, without anyone running `lease release`."""
    calls = _with_net_calls(monkeypatch)
    _lease_pie(capsys, PBW, "ghost")
    _pie_start(capsys, PBW, "ghost")
    clock["t"] += 601
    _status(capsys, PBW)
    assert calls == [PBW] or [c.lower() for c in calls] == [PBW.lower()]


def test_ttl_reap_leaves_a_foreign_live_session_alone(monkeypatch, capsys, clock, editors):
    calls = _with_net_calls(monkeypatch)
    _lease_pie(capsys, PBW, "ghost")
    clock["t"] += 601
    editors[PBW.lower()].start()           # a human pressed Play later: not uap's session
    editors[PBW.lower()].started_at = clock["t"] + 1000
    _status(capsys, PBW)
    assert calls == []


def test_plugin_forces_standalone_one_client_and_saves():
    root = pathlib.Path(__file__).resolve().parents[2]
    cpp = (root / "Plugin/Source/UnrealAgentPlayer/Private/UAPAgentSubsystem.cpp").read_text()
    body = cpp.split("UUAPAgentSubsystem::RestorePIENetObject()")[1].split("namespace")[0]
    assert "SetPlayNetMode(PIE_Standalone)" in body
    assert "SetPlayNumberOfClients(1)" in body
    assert "SaveConfig()" in body


def test_plugin_clears_additional_server_game_options():
    root = pathlib.Path(__file__).resolve().parents[2]
    cpp = (root / "Plugin/Source/UnrealAgentPlayer/Private/UAPAgentSubsystem.cpp").read_text()
    body = cpp.split("UUAPAgentSubsystem::RestorePIENetObject()")[1].split("namespace")[0]
    # The field is private on ULevelEditorPlaySettings (direct access is C2248), so it is cleared via reflection.
    assert "Settings->AdditionalServerGameOptions" not in body
    assert 'FindFProperty<FStrProperty>(ULevelEditorPlaySettings::StaticClass(), TEXT("AdditionalServerGameOptions"))' in body
    assert "OptionsPtr->Empty()" in body
    assert "bHadOptions" in body.split("const bool bChanged")[1].split("if (bChanged)")[0]
