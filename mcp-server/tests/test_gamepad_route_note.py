"""Gamepad BUTTON injection says which route it took (ClickUp 86ak7xhtp).

A button is Slate-routed by design, so it reaches gameplay only while the viewport holds Slate
focus. The call used to report a bare ok; now the result names the route and the verbs that do
reach Enhanced Input. Sticks take the viewport route and carry no warning note.
"""
import asyncio
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.tools import input as tin


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _stub(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, project=None: (seen.append((f, p)) or True))
    return seen


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_rc_button_reports_slate_route_and_the_alternative(monkeypatch, capsys):
    _stub(monkeypatch)
    assert cli.main(["rc", "InjectGamepad", '{"Button": "TriggerRight", "bPressed": true}']) == 0
    body = _out(capsys)
    assert body["route"] == "slate"
    assert "input hold" in body["note"] and "input action" in body["note"]


def test_rc_stick_is_viewport_with_no_note(monkeypatch, capsys):
    _stub(monkeypatch)
    assert cli.main(["rc", "InjectGamepad", '{"Button": "LeftStickX", "AnalogValue": 1.0}']) == 0
    body = _out(capsys)
    assert body["route"] == "viewport" and "note" not in body


def test_rc_stick_with_slate_user_is_slate(monkeypatch, capsys):
    _stub(monkeypatch)
    cli.main(["rc", "InjectGamepad", '{"Button": "LeftStickX", "SlateUser": "0"}'])
    assert _out(capsys)["route"] == "slate"


def test_other_rc_calls_gain_no_route(monkeypatch, capsys):
    _stub(monkeypatch)
    cli.main(["rc", "InjectKey", '{"Key": "W"}'])
    assert "route" not in _out(capsys)


def test_mcp_tool_reports_route():
    class RC:
        async def call_preset(self, *a, **k):
            return True
    async def fake_call(rc, fn, params, path):
        return True
    orig = tin._call
    tin._call = fake_call
    try:
        r = asyncio.run(tin.input_gamepad(rc=None, py_exec=None, button="TriggerLeft", pressed=True))
        s = asyncio.run(tin.input_gamepad(rc=None, py_exec=None, button="RightStickY", pressed=True))
    finally:
        tin._call = orig
    assert r["route"] == "slate" and "input hold" in r["note"]
    assert s["route"] == "viewport" and "note" not in s
