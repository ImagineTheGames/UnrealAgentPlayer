"""`uap viewport pose --instance <sel>` never moves a viewport other than the named one [17tm467jxug].

`--instance` was parsed and ignored, so the pose went to the default editor. The pose is a LEVEL
EDITOR verb (the runtime preset of a `-game` client has no such function), so a named editor gets
it on its own port and a game client is refused.
"""
import json

import pytest

from unreal_agent_player import cli

DEFAULT_PORT = 30010
NAMED_PORT = 30123
ARGV = ["viewport", "pose", "--location", "1,2,3"]


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Every RemoteControl request, as (port, preset, func). The real _run_parsed and _rc_call run."""
    calls = []

    class FakeRC:
        def __init__(self, port=None, **kw):
            self.port = port

        async def call_preset(self, func, params, preset=None):
            calls.append((self.port, preset, func))
            return json.dumps({"ok": True, "pane": "Viewport1"})

        async def aclose(self):
            pass

    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.delenv("UAP_INSTANCE", raising=False)
    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    monkeypatch.setattr(cli, "_rc_port_for", lambda p: DEFAULT_PORT)
    monkeypatch.setattr(cli, "_exec_rc_port_of", lambda pid, p: NAMED_PORT)
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_keepalive_lease", lambda *a, **k: None)
    # The lease / machine-lock bookkeeping is not under test and would touch this workstation.
    monkeypatch.setattr(cli, "_guard_fast", lambda *a, **k: {})
    return calls


def _processes(monkeypatch, nodes):
    class FakeDiscovery:
        def __init__(self, *a, **k):
            pass

        def _matches_project(self, n):
            return True

        def _matches_instance(self, n):
            return True

        def list_nodes(self):
            return nodes

    monkeypatch.setattr(cli, "PythonRemoteExecClient", FakeDiscovery)
    monkeypatch.setattr(cli._instance_scope, "check_owner", lambda *a, **k: None)
    monkeypatch.setattr(cli._packaged_scan, "scan_packaged_clients", list)
    monkeypatch.setattr(cli._packaged_scan, "select_packaged", lambda rows, sel: [])


def _run(capsys, instance):
    rc = cli.main([*ARGV, "--instance", instance])
    return rc, json.loads(capsys.readouterr().out)


def _editor(pid):
    return {"role": "editor", "pid": pid, "cmdline": "UnrealEditor.exe"}


def _game(pid):
    return {"role": "game", "pid": pid, "cmdline": "-game -UAPRCPort=30200"}


def test_pose_reaches_the_named_editor_not_the_default_one(sent, monkeypatch, capsys):
    _processes(monkeypatch, [_editor(123)])
    rc, body = _run(capsys, "pid:123")
    assert rc == 0 and body["ok"] is True
    assert sent == [(NAMED_PORT, cli._contract.DEFAULT_PRESET, "LevelViewportPose")]


def test_pose_for_a_game_client_is_refused_and_nothing_is_sent(sent, monkeypatch, capsys):
    _processes(monkeypatch, [_game(123)])
    rc, body = _run(capsys, "pid:123")
    assert rc == 1 and body["ok"] is False
    assert "-game client" in body["error"]
    assert sent == []


@pytest.mark.parametrize("nodes", [[], [_game(1), _game(2)], [_editor(1), _game(2)]],
                         ids=["no-match", "two-clients", "editor-and-client"])
def test_unmatched_or_ambiguous_selector_sends_nothing(sent, monkeypatch, capsys, nodes):
    _processes(monkeypatch, nodes)
    rc, body = _run(capsys, "pid:123")
    assert rc == 1 and body["ok"] is False and body["error"]
    assert sent == []
