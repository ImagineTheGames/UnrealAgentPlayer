"""`uap rc ExecuteConsoleCommand Command=quit` is refused, not acked (86akc8b29)."""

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


@pytest.mark.parametrize("cmd", ["quit", "QUIT", " exit", "quit_editor", "Exit now"])
def test_rc_refuses_quit_family(monkeypatch, capsys, cmd):
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: pytest.fail("must not be sent"))
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    rc = cli.main(["rc", "ExecuteConsoleCommand", json.dumps({"Command": cmd})])
    out = _out(capsys)
    assert rc == 1 and not out["ok"]
    assert "uap game close" in out["error"] and "NOT sent" in out["error"]


def test_rc_batch_refuses_quit(monkeypatch, capsys):
    rc = cli.main(["rc-batch", "stat fps", "quit"])
    out = _out(capsys)
    assert rc == 1 and not out["ok"] and "uap game close" in out["error"]


def test_rc_allows_quit_lookalikes(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: sent.append(p) or "")
    rc = cli.main(["rc", "ExecuteConsoleCommand", json.dumps({"Command": "quitters.debug 1"})])
    assert rc == 0 and sent
