"""`uap rc CallTestHelper Name=<bare>` resolves a unique helper, flags ambiguity (17tm466fyv8)."""

import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.cli import _resolve_helper_name


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli, "_live_contract", lambda p: None)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


HELPERS = [{"name": "UA::IsDoorOpen"}, {"name": "UA::Ping"}, {"name": "UB::Ping"}]


def test_resolve_unit():
    assert _resolve_helper_name("IsDoorOpen", HELPERS) == ("resolved", "UA::IsDoorOpen")
    assert _resolve_helper_name("isdooropen", HELPERS) == ("resolved", "UA::IsDoorOpen")
    assert _resolve_helper_name("Ping", HELPERS) == ("ambiguous", ["UA::Ping", "UB::Ping"])
    assert _resolve_helper_name("Nope", HELPERS) == ("full", "Nope")
    assert _resolve_helper_name("UA::Ping", HELPERS) == ("full", "UA::Ping")


def test_bare_unique_is_rewritten(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_helpers_payload", lambda p: HELPERS)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: sent.append((f, dict(p))) or '{"ok":true}')
    rc = cli.main(["rc", "CallTestHelper", "Name=IsDoorOpen", "JsonArgs={}"])
    assert rc == 0 and sent[0][1]["Name"] == "UA::IsDoorOpen"


def test_bare_ambiguous_not_sent(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_helpers_payload", lambda p: HELPERS)
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: pytest.fail("must not be sent"))
    rc = cli.main(["rc", "CallTestHelper", "Name=Ping", "JsonArgs={}"])
    out = _out(capsys)
    assert rc == 1 and out["error"]["code"] == "HELPER_AMBIGUOUS"
    assert out["error"]["candidates"] == ["UA::Ping", "UB::Ping"]
    assert "UA::Ping" in out["error"]["message"] and "UB::Ping" in out["error"]["message"]


def test_unknown_message_is_actionable(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_helpers_payload", lambda p: HELPERS)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: json.dumps(
        {"ok": False, "error": {"code": "HELPER_UNKNOWN", "message": "helper not found"}}))
    cli.main(["rc", "CallTestHelper", "Name=Nope", "JsonArgs={}"])
    err = _out(capsys)["result"]["error"]
    assert err["code"] == "HELPER_UNKNOWN"
    assert "Class::Function" in err["message"] and "uap helpers" in err["message"]


def test_listing_failure_falls_through(monkeypatch, capsys):
    from unreal_agent_player.errors import AgentError, ErrorCode

    def boom(p):
        raise AgentError(ErrorCode.UE_OBJECT_NOT_FOUND, "x", recoverable=False)
    sent = []
    monkeypatch.setattr(cli, "_helpers_payload", boom)
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, proj=None: sent.append(dict(p)) or '{"ok":true}')
    rc = cli.main(["rc", "CallTestHelper", "Name=IsDoorOpen", "JsonArgs={}"])
    assert rc == 0 and sent[0]["Name"] == "IsDoorOpen"
