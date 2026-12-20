"""Net emulation on a standalone -game client (17tm467eczt).

The PIE guard asks the EDITOR whether PIE is live. A -game client has no PIE and no editor to
crash, so with --instance at one the guard must not apply. `uap console` was also missing from
the verbs that resolve --instance, so it silently hit the editor. PIE behaviour is unchanged.
"""

import json

import pytest

from unreal_agent_player import cli

GAME = {"port": 30099, "preset": "UAP_RuntimePreset", "pid": 4242, "role": "game"}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _fake(monkeypatch, in_pie=False):
    sent = []

    def fake(func, params, project=None):
        sent.append((func, dict(params)))
        return in_pie if func == "IsInPIE" else ""

    monkeypatch.setattr(cli, "_rc_call", fake)
    return sent


def test_console_and_net_resolve_instance():
    assert "console" in cli._INSTANCE_RC_CMDS and "net" in cli._INSTANCE_RC_CMDS


@pytest.mark.parametrize("cmd", ["net PktLag=100", "NetEmulation.PktLoss 20", "PktLag 50"])
def test_game_target_skips_pie_guard(monkeypatch, cmd):
    sent = _fake(monkeypatch)
    monkeypatch.setattr(cli, "_RC_TARGET", [GAME])
    assert cli._net_emulation_refusal(cmd, None, scan=False) is None
    assert cli._net_emulation_refusal("execute_console_command(w, 'NetEmulation.Off')", None, scan=True) is None
    assert not sent                      # never even asked the editor


def test_editor_without_pie_still_refused(monkeypatch):
    _fake(monkeypatch, in_pie=False)
    assert "needs a live PIE world" in cli._net_emulation_refusal("net PktLag=100", None, scan=False)


def test_editor_with_pie_still_allowed(monkeypatch):
    _fake(monkeypatch, in_pie=True)
    assert cli._net_emulation_refusal("net PktLag=100", None, scan=False) is None


def test_console_instance_game_sends_net_command(monkeypatch, capsys):
    sent = _fake(monkeypatch)
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda i, p, *_a: GAME)
    monkeypatch.setattr(cli, "_standalone_instance_selected", lambda a, t: True)
    assert cli.main(["console", "net", "PktLag=100", "--instance", "pid:4242"]) == 0
    assert sent == [("ExecuteConsoleCommand", {"Command": "net PktLag=100"})]


def test_net_lag_loss_timeout_off(monkeypatch, capsys):
    sent = _fake(monkeypatch, in_pie=True)
    assert cli.main(["net", "lag", "120"]) == 0
    assert cli.main(["net", "loss", "30"]) == 0
    assert cli.main(["net", "timeout"]) == 0
    assert cli.main(["net", "off"]) == 0
    cmds = [p["Command"] for f, p in sent if f == "ExecuteConsoleCommand"]
    assert cmds == ["NetEmulation.PktLag 120", "NetEmulation.PktLoss 30", "NetEmulation.PktIncomingLoss 30",
                    "NetEmulation.PktLoss 100", "NetEmulation.PktIncomingLoss 100", "NetEmulation.Off"]


def test_net_refused_on_editor_without_pie(monkeypatch, capsys):
    sent = _fake(monkeypatch, in_pie=False)
    assert cli.main(["net", "lag", "100"]) == 1
    assert "needs a live PIE world" in _out(capsys)["error"]
    assert all(f != "ExecuteConsoleCommand" for f, _ in sent)


def test_net_instance_game_no_pie_check(monkeypatch, capsys):
    sent = _fake(monkeypatch)
    monkeypatch.setattr(cli, "_resolve_instance_target", lambda i, p, *_a: GAME)
    monkeypatch.setattr(cli, "_standalone_instance_selected", lambda a, t: True)
    assert cli.main(["net", "timeout", "--instance", "pid:4242"]) == 0
    assert all(f != "IsInPIE" for f, _ in sent)
    assert "ConnectionTimeout" in _out(capsys)["hint"]


@pytest.mark.parametrize("argv", [["net", "lag"], ["net", "loss", "150"], ["net", "lag", "-5"]])
def test_net_bad_values(monkeypatch, capsys, argv):
    _fake(monkeypatch, in_pie=True)
    assert cli.main(argv) == 2
