"""`uap exec --defer --instance <client>` goes to that client, never to the editor [17tm467jxhw]."""
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode

EDITOR_PORT = 30010
CLIENT_PORT = 30123
CMD = "ke BP_Item_C_0 Grab"


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Every RemoteControl request, as (port, preset, func, params). The real _rc_call runs."""
    calls = []

    class FakeRC:
        def __init__(self, port=None, **kw):
            self.port = port

        async def call_preset(self, func, params, preset=None):
            calls.append((self.port, preset, func, params))
            return "deferred on client 0 (Map): " + params["Command"]

        async def aclose(self):
            pass

    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.delenv("UAP_INSTANCE", raising=False)
    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    monkeypatch.setattr(cli, "_rc_port_for", lambda p: EDITOR_PORT)
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_keepalive_lease", lambda *a, **k: None)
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
    monkeypatch.setattr(cli._packaged_scan, "scan_packaged_clients", lambda: [])
    monkeypatch.setattr(cli._packaged_scan, "select_packaged", lambda rows, sel: [])


def _run(capsys, instance):
    rc = cli.main(["exec", "--defer", CMD, "--instance", instance])
    return rc, json.loads(capsys.readouterr().out)


def _game(pid, cmdline=f"-game -UAPRCPort={CLIENT_PORT}"):
    return {"role": "game", "pid": pid, "cmdline": cmdline}


def test_defer_goes_to_the_named_client_not_the_editor(sent, monkeypatch, capsys):
    _processes(monkeypatch, [_game(123)])
    rc, body = _run(capsys, "pid:123")
    assert rc == 0 and body["ok"] is True
    assert sent == [(CLIENT_PORT, cli._RUNTIME_PRESET, "ExecuteConsoleCommand",
                     {"Command": "DEFER " + CMD, "Client": "0"})]


@pytest.mark.parametrize("nodes", [
    [],                                  # nothing matches
    [_game(1), _game(2)],                # ambiguous
    [_game(123, cmdline="-game")],       # no -UAPRCPort: unreachable in-engine
], ids=["no-match", "ambiguous", "no-rc-port"])
def test_unreachable_client_is_an_error_and_nothing_is_sent(sent, monkeypatch, capsys, nodes):
    _processes(monkeypatch, nodes)
    rc, body = _run(capsys, "pid:123")
    assert rc == 1 and body["ok"] is False and body["error"]
    assert sent == []


def test_dead_client_port_does_not_fall_back_to_the_editor(sent, monkeypatch, capsys):
    _processes(monkeypatch, [_game(123)])
    ports = []

    class DeadRC:
        def __init__(self, port=None, **kw):
            ports.append(port)

        async def call_preset(self, *a, **k):
            raise AgentError(ErrorCode.UE_EDITOR_BUSY, "connection refused")

        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "RemoteControlClient", DeadRC)
    rc, body = _run(capsys, "pid:123")
    assert rc == 1 and body["ok"] is False
    assert ports == [CLIENT_PORT]


def test_defer_refuses_an_unresolved_selector(sent, capsys):
    """Belt and braces: reached without a resolved target, it must not default to the editor."""
    args = cli.argparse.Namespace(code=CMD, project=None, instance="pid:123", defer=True)
    assert cli._exec(args) == 1
    assert "nothing was queued" in json.loads(capsys.readouterr().out)["error"].lower()
    assert sent == []
