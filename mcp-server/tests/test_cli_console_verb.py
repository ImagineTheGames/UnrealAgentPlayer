"""`uap console <cmd>` verb and the ExecConsole alias message (86akfq7mb)."""

import json

import pytest

from unreal_agent_player import cli


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])



def test_console_sends_execute_console_command(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: sent.append((f, p)) or "done")
    rc = cli.main(["console", "stat", "fps"])
    assert rc == 0 and _out(capsys)["ok"]
    assert sent == [("ExecuteConsoleCommand", {"Command": "stat fps"})]


def test_rc_execconsole_points_at_console_verb(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: pytest.fail("must not call RC"))
    rc = cli.main(["rc", "ExecConsole", "Command=stat fps"])
    out = _out(capsys)
    assert rc == 2 and not out["ok"] and "uap console" in out["error"]
