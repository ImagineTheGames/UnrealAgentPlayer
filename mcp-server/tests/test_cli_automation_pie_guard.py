"""`Automation RunTests` while PIE is live refuses (Iris teardown crash 17tm467hhep)."""

import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.tools import console as _console

MSG = "PIE is live: automation refused (Iris teardown crash 17tm467hhep); stop PIE or wait"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _rc(monkeypatch, live):
    sent = []

    def fake(func, params, project=None):
        if func in ("IsPIEInProgress", "IsInPIE"):
            return live
        sent.append((func, dict(params)))
        return "done"

    monkeypatch.setattr(cli, "_rc_call", fake)
    return sent


@pytest.mark.parametrize("cmd", ["Automation RunTests SchoolsOut.Janitor", "automation runtests X;Quit",
                                 "DEFER Automation RunTests X", "Automation RunAll", "  automation RunFilter Smoke"])
def test_console_refuses_automation_while_pie_live(monkeypatch, capsys, cmd):
    sent = _rc(monkeypatch, True)
    assert cli.main(["console", *cmd.split()]) == 1
    out = _out(capsys)
    assert not out["ok"] and MSG in out["error"]
    assert sent == []


def test_console_allows_automation_without_pie(monkeypatch, capsys):
    sent = _rc(monkeypatch, False)
    assert cli.main(["console", "Automation", "RunTests", "X"]) == 0
    assert sent == [("ExecuteConsoleCommand", {"Command": "Automation RunTests X"})]


def test_console_other_commands_unaffected_in_pie(monkeypatch, capsys):
    sent = _rc(monkeypatch, True)
    assert cli.main(["console", "Automation", "List"]) == 0
    assert cli.main(["console", "stat", "fps"]) == 0
    assert len(sent) == 2


def test_rc_batch_refuses_automation_while_pie_live(monkeypatch, capsys):
    _rc(monkeypatch, True)
    assert cli.main(["rc-batch", "stat fps", "Automation RunTests X"]) == 1
    assert MSG in _out(capsys)["error"]


def test_exec_refuses_automation_python_while_pie_live(monkeypatch, capsys):
    _rc(monkeypatch, True)
    ran = []
    monkeypatch.setattr(cli, "PythonRemoteExecClient",
                        lambda *a, **k: pytest.fail("must not run"))
    code = "unreal.SystemLibrary.execute_console_command(w, 'Automation RunTests X')"
    assert cli.main(["exec", code]) == 1
    assert MSG in _out(capsys)["error"] and ran == []


def test_editor_unreachable_does_not_refuse(monkeypatch):
    def boom(func, params, project=None):
        raise cli.AgentError("down")
    monkeypatch.setattr(cli, "_rc_call", boom)
    assert cli._automation_pie_refusal("Automation RunTests X", None, scan=False) is None


def test_standalone_game_target_not_refused(monkeypatch):
    _rc(monkeypatch, True)
    monkeypatch.setattr(cli, "_RC_TARGET", [{"role": "game", "port": 1, "preset": "p"}])
    assert cli._automation_pie_refusal("Automation RunTests X", None, scan=False) is None


def test_mcp_exec_console_refuses_while_playing():
    import asyncio

    class RC:
        async def call_function(self, *a, **k):
            return {"ReturnValue": "Playing"}

        async def exec_console(self, c):
            raise AssertionError("must not run")

    res = asyncio.run(_console.exec_console(rc=RC(), py_exec=None, command="Automation RunTests X"))
    assert not res["ok"] and MSG in res["error"]
