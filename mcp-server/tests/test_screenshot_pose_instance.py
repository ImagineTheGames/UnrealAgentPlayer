"""`uap screenshot <level-viewport flag> --instance <game client>` is refused up front [17tm467n6v3].

The pose flags are served by `CaptureLevelViewport`, which only the editor has. Sent to a `-game`
client it failed in a way that read like an out-of-date plugin.
"""
import json

import pytest

from unreal_agent_player import cli

DEFAULT_PORT = 30010
NAMED_PORT = 30123


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Every RemoteControl request, as (port, preset, func). The real _run_parsed and _rc_call run."""
    calls = []

    class FakeRC:
        def __init__(self, port=None, **kw):
            self.port = port

        async def call_preset(self, func, params, preset=None):
            calls.append((self.port, preset, func))
            if func == "CaptureLevelViewport":
                with open(params["Filename"], "wb") as fh:  # noqa: ASYNC230
                    fh.write(b"x")
            return json.dumps({"ok": True})

        async def aclose(self):
            pass

    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.delenv("UAP_INSTANCE", raising=False)
    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    monkeypatch.setattr(cli, "_rc_port_for", lambda p: DEFAULT_PORT)
    monkeypatch.setattr(cli, "_exec_rc_port_of", lambda pid, p: NAMED_PORT)
    monkeypatch.setattr(cli, "_exec_project_name", lambda p: "Proj")
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_keepalive_lease", lambda *a, **k: None)
    # The lease / machine-lock bookkeeping is not under test and would touch this workstation.
    monkeypatch.setattr(cli, "_guard_fast", lambda *a, **k: {})
    monkeypatch.setattr(cli, "_run_under_machine_lock", lambda args, *a, **k: _on_target(args))
    return calls


def _on_target(args):
    """Stand-in for the machine lock: it makes the resolved editor target live, then runs the verb."""
    cli._RC_TARGET[0] = cli._INSTANCE_TARGET[0]
    try:
        return args.func(args)
    finally:
        cli._RC_TARGET[0] = None


def _process(monkeypatch, role):
    node = {"role": role, "pid": 123,
            "cmdline": "-game -UAPRCPort=30200" if role == "game" else "UnrealEditor.exe"}

    class FakeDiscovery:
        def __init__(self, *a, **k):
            pass

        def _matches_project(self, n):
            return True

        def _matches_instance(self, n):
            return True

        def list_nodes(self):
            return [node]

    monkeypatch.setattr(cli, "PythonRemoteExecClient", FakeDiscovery)
    monkeypatch.setattr(cli._instance_scope, "check_owner", lambda *a, **k: None)


def _run(capsys, tmp_path, *flags):
    out = tmp_path / "shot.png"
    rc = cli.main(["screenshot", str(out), "--instance", "pid:123", *flags])
    return rc, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("flags", [
    ["--location", "1,2,3"], ["--rotation", "-10,0,0"], ["--look-at", "1,2,3"],
    ["--fov", "90"], ["--pane", "active"], ["--editor"],
], ids=lambda f: f[0])
def test_level_viewport_flag_on_a_game_client_is_refused_and_nothing_is_sent(
        sent, monkeypatch, capsys, tmp_path, flags):
    _process(monkeypatch, "game")
    rc, body = _run(capsys, tmp_path, *flags)
    assert rc == 1 and body["ok"] is False
    assert "game client cannot" in body["error"]
    assert sent == []


def test_pose_screenshot_of_a_named_editor_still_reaches_it(sent, monkeypatch, capsys, tmp_path):
    _process(monkeypatch, "editor")
    rc, body = _run(capsys, tmp_path, "--location", "1,2,3")
    assert rc == 0 and body["ok"] is True
    assert (NAMED_PORT, cli._contract.DEFAULT_PRESET, "CaptureLevelViewport") in sent
