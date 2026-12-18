"""`uap pie client remove N` removes ONE PIE client and only reports ok once it is gone.

The plugin schedules the teardown for the next editor tick (never inside the RemoteControl call),
so the CLI must poll ListClients: ok has to mean GONE, not asked. Refusals (host, unknown client,
no PIE) come back from the plugin as an envelope and are relayed verbatim. [17tm4671m6q]
"""

import json

import pytest

from unreal_agent_player import cli


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 0.0}
    monkeypatch.setattr(cli.time, "monotonic", lambda: state["now"])
    monkeypatch.setattr(cli.time, "sleep", lambda s: state.__setitem__("now", state["now"] + s))
    return state


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _clients(*ids):
    return json.dumps({"ok": True, "count": len(ids), "clients": [{"client": i} for i in ids]})


def _stub(monkeypatch, remove, listed):
    calls = []

    def fake(func, params, project=None):
        calls.append((func, params))
        if func == "RemovePIEClient":
            return remove
        if func == "ListClients":
            return listed() if callable(listed) else listed
        raise AssertionError(f"unexpected RC call {func}")

    monkeypatch.setattr(cli, "_rc_call", fake)
    return calls


_SCHEDULED = json.dumps({"ok": True, "scheduled": True, "client": 2, "remaining": [0, 1]})


def test_remove_sends_the_client_then_polls_until_it_is_gone(monkeypatch, capsys, clock):
    seq = iter([_clients(0, 1, 2), _clients(0, 1, 2), _clients(0, 1), _clients(0, 1)])
    calls = _stub(monkeypatch, _SCHEDULED, lambda: next(seq))
    assert cli.main(["pie", "client", "remove", "2"]) == 0
    body = _out(capsys)
    assert body["ok"] is True and body["removed"] == 2 and body["remaining"] == [0, 1]
    assert calls[0] == ("RemovePIEClient", {"Client": 2})
    assert [c[0] for c in calls].count("ListClients") == 4   # kept asking until it vanished, then once more after settling


def test_refusal_is_relayed_and_nothing_is_polled(monkeypatch, capsys, clock):
    refusal = json.dumps({"ok": False, "scheduled": False, "client": 0,
                          "error": "client 0 is the host"})
    calls = _stub(monkeypatch, refusal, _clients(0, 1))
    assert cli.main(["pie", "client", "remove", "0"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and "host" in body["error"]
    assert all(c[0] != "ListClients" for c in calls)


def test_client_that_never_goes_fails_instead_of_acking(monkeypatch, capsys, clock):
    _stub(monkeypatch, _SCHEDULED, _clients(0, 1, 2))
    assert cli.main(["pie", "client", "remove", "2", "--timeout", "3"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["removed"] is False
    assert "still listed" in body["error"]
    assert clock["now"] >= 3


def test_session_that_ended_with_the_client_fails_instead_of_acking(monkeypatch, capsys, clock):
    seq = iter([_clients(0, 1, 2), _clients(0, 1), _clients()])
    _stub(monkeypatch, _SCHEDULED, lambda: next(seq))
    assert cli.main(["pie", "client", "remove", "2"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["remaining"] == [] and "PIE ended" in body["error"]
