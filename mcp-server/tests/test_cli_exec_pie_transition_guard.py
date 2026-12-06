"""`uap exec` / `exec-file` must not run editor Python while PIE is starting or stopping.

Bug [17tm466kmjv]: a remote-exec that landed in a PIE start/stop re-entered TaskGraph and crashed
the shared editor. The engine's exec channel is not ours, so the CLI asks the plugin for
GetPIETransitionState first, waits with backoff, and refuses with PIE_TRANSITION_BUSY.
"""

import argparse
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode

_RC_404 = 'Remote Control preset call returned 404: "Unable to resolve the preset field."'


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.delenv("UAP_PIE_TRANSITION_WAIT", raising=False)


@pytest.fixture
def clock(monkeypatch):
    st = {"now": 0.0, "sleeps": []}
    monkeypatch.setattr(cli.time, "monotonic", lambda: st["now"])

    def sleep(s):
        st["sleeps"].append(s)
        st["now"] += s
    monkeypatch.setattr(cli.time, "sleep", sleep)
    return st


def _rc(monkeypatch, table):
    calls = []

    def fake(func, params, project=None):
        calls.append(func)
        val = table[func]
        if callable(val):
            val = val()
        if isinstance(val, Exception):
            raise val
        return val
    monkeypatch.setattr(cli, "_rc_call", fake)
    return calls


def test_idle_and_live_do_not_block(monkeypatch, clock):
    for state in ("idle", "live"):
        _rc(monkeypatch, {"GetPIETransitionState": state})
        assert cli._exec_pie_transition_refusal("P") is None
    assert clock["sleeps"] == []


def test_waits_out_a_start_then_allows(monkeypatch, clock):
    seq = iter(["starting", "starting", "live"])
    _rc(monkeypatch, {"GetPIETransitionState": lambda: next(seq)})
    assert cli._exec_pie_transition_refusal("P") is None
    assert clock["sleeps"] == [0.25, 0.5]          # backoff, no real time spent


def test_stuck_transition_refuses_with_code_and_hint(monkeypatch, clock):
    _rc(monkeypatch, {"GetPIETransitionState": "stopping"})
    body = cli._exec_pie_transition_refusal("P", wait_s=5)
    assert body["ok"] is False
    assert body["code"] == ErrorCode.PIE_TRANSITION_BUSY.value
    assert body["pie_transition_state"] == "stopping"
    assert "NOT run" in body["error"] and "5s" in body["error"]
    assert "--allow-pie-transition" in body["retry_hint"]
    assert clock["now"] >= 5


def test_env_wait_override(monkeypatch, clock):
    monkeypatch.setenv("UAP_PIE_TRANSITION_WAIT", "1")
    _rc(monkeypatch, {"GetPIETransitionState": "starting"})
    assert cli._exec_pie_transition_refusal("P")["code"] == "PIE_TRANSITION_BUSY"
    assert clock["now"] < 5


def test_old_plugin_falls_back_to_queued_start_inference(monkeypatch, clock):
    err = AgentError(ErrorCode.UE_OBJECT_NOT_FOUND, _RC_404)
    _rc(monkeypatch, {"GetPIETransitionState": err, "IsPIEInProgress": True, "IsInPIE": False})
    assert cli._pie_transition_state("P") == "starting"
    _rc(monkeypatch, {"GetPIETransitionState": err, "IsPIEInProgress": True, "IsInPIE": True})
    assert cli._pie_transition_state("P") == "idle"
    _rc(monkeypatch, {"GetPIETransitionState": err, "IsPIEInProgress": False, "IsInPIE": False})
    assert cli._pie_transition_state("P") == "idle"


def test_unreachable_editor_fails_open(monkeypatch, clock):
    _rc(monkeypatch, {"GetPIETransitionState": AgentError(ErrorCode.UE_UNREACHABLE, "down")})
    assert cli._pie_transition_state("P") is None
    assert cli._exec_pie_transition_refusal("P") is None


def _args(**over):
    ns = {"code": "print(1)", "project": "P", "instance": None, "unsafe_level_load": False,
          "level_guard": "refuse", "agent": None, "script_path": None,
          "allow_pie_writes": False}
    ns.update(over)
    return argparse.Namespace(**ns)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_exec_refuses_and_never_reaches_the_editor(monkeypatch, clock, capsys):
    _rc(monkeypatch, {"GetPIETransitionState": "starting"})
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_net_emulation_refusal", lambda *a, **k: None)

    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("exec reached the editor during PIE transition")
    monkeypatch.setattr(cli, "PythonRemoteExecClient", Boom)
    assert cli._exec(_args()) == 1
    assert _out(capsys)["code"] == "PIE_TRANSITION_BUSY"


def test_allow_flag_skips_the_check(monkeypatch, clock, capsys):
    calls = _rc(monkeypatch, {"GetPIETransitionState": "starting"})
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_net_emulation_refusal", lambda *a, **k: None)

    class Reached(Exception):
        pass

    class Fake:
        def __init__(self, *a, **k):
            raise Reached()
    monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)
    with pytest.raises(Reached):
        cli._exec(_args(allow_pie_transition=True))
    assert "GetPIETransitionState" not in calls
