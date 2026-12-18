"""`uap exec` against a busy editor: bounded, named, and no abandoned HTTP polls.

17tm467bn38: `uap exec` hung >180s on a plain asset read. A busy editor still answers multicast
discovery and connects back, but never answers the identity probe; each probe waited the 30s
COMMAND timeout, re-advertised 4 times, per node: 4 x 30s = 120s a node, past 180s with a second
node or the logged-probe fallback, and the error (if any) said "remote exec off".

17tm467c0tw: every RemoteControl HTTP poll made while the editor's game thread is held times out
client-side; the engine later fails to write the reply and logs `socket_send_failure` as an
ERROR, which fails automation specs that count errors. `uap exec` made several such polls
(PIE transition state ...) before it ever ran code. The gate answers from a UDP ping instead.
"""

import socket
import time

import pytest

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.transport import PythonRemoteExecClient

from .test_python_remote_exec import _FakeEditor, _multicast_available, _new_client


@pytest.mark.skipif(not _multicast_available(), reason="multicast port unavailable")
def test_probe_of_a_busy_node_is_bounded_and_says_busy(monkeypatch):
    """A node that connects back but answers late: UE_EDITOR_BUSY inside the probe bound, not
    4 x exec_timeout. The 3s reply delay stands in for a held game thread."""
    monkeypatch.setenv("UAP_EXEC_PROBE_TIMEOUT", "0.5")
    client = _new_client(discovery_timeout=3.0, exec_timeout=30.0, node_project_substr="Fake")
    t0 = time.monotonic()
    with _FakeEditor("busy-node", {client._node_id}, delay=3.0), \
            pytest.raises(AgentError) as err:
        client.exec_python("print('x')")
    elapsed = time.monotonic() - t0
    assert err.value.code is ErrorCode.UE_EDITOR_BUSY
    assert "BUSY" in err.value.message and "NOT run" in err.value.message
    assert elapsed < 8.0, f"busy probe took {elapsed:.1f}s; the old path took 4 x exec_timeout"
    assert client._command_delivered is False   # the caller's script was never sent


def test_select_phase_has_an_overall_deadline(monkeypatch):
    """Several slow nodes cannot add up: the discover+identify phase has its own bound."""
    monkeypatch.setenv("UAP_EXEC_SELECT_TIMEOUT", "0.2")
    client = PythonRemoteExecClient(node_project_substr="Fake")
    probed = []

    def slow_probe(mcast, dest, node):
        probed.append(node)
        time.sleep(0.3)
        return {"node": node, "project": "Fake", "role": "editor", "pid": 1, "cmdline": ""}

    monkeypatch.setattr(client, "_probe_node", slow_probe)
    with pytest.raises(AgentError) as err:
        client._select_node(None, ("x", 1), ["n1", "n2", "n3"])
    assert err.value.code is ErrorCode.UE_EDITOR_BUSY
    assert probed == ["n1"]


@pytest.mark.skipif(not _multicast_available(), reason="multicast port unavailable")
def test_healthy_node_still_works_with_probe_bound(monkeypatch):
    monkeypatch.setenv("UAP_EXEC_PROBE_TIMEOUT", "0.5")
    client = _new_client(discovery_timeout=4.0, exec_timeout=4.0, node_project_substr="Fake")
    with _FakeEditor("ok-node", {client._node_id}):
        res = client.exec_python("print('hello')")
    assert res["success"] is True


def test_editor_busy_is_a_transport_error():
    assert ErrorCode.domain_of(ErrorCode.UE_EDITOR_BUSY) == "transport"


# --- the gate ----------------------------------------------------------------------------------


class _Pinger:
    def __init__(self, answers: bool):
        self.answers = answers

    def __call__(self, **kw):
        return self

    def responds_to_ping(self, timeout=1.5):
        return self.answers


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.setenv("UAP_BUSY_GATE", "1")
    monkeypatch.setenv("UAP_BUSY_PING_TIMEOUT", "0.1")


def _listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s, s.getsockname()[1]


def test_gate_refuses_when_process_alive_but_silent(gate_on, monkeypatch):
    lst, port = _listener()
    try:
        monkeypatch.setenv("UAP_RC_PORT", str(port))
        monkeypatch.setattr(cli, "PythonRemoteExecClient", _Pinger(False))
        body = cli._exec_editor_busy_refusal("P")
    finally:
        lst.close()
    assert body["ok"] is False
    assert body["code"] == "UE_EDITOR_BUSY"
    assert "socket_send_failure" in body["error"]


def test_gate_passes_when_editor_pongs(gate_on, monkeypatch):
    lst, port = _listener()
    try:
        monkeypatch.setenv("UAP_RC_PORT", str(port))
        monkeypatch.setattr(cli, "PythonRemoteExecClient", _Pinger(True))
        assert cli._exec_editor_busy_refusal("P") is None
    finally:
        lst.close()


def test_gate_fails_open_when_nothing_listens(gate_on, monkeypatch):
    """No pong AND no RC listener = editor down: the normal path reports that, not 'busy'."""
    lst, port = _listener()
    lst.close()
    monkeypatch.setenv("UAP_RC_PORT", str(port))
    monkeypatch.setattr(cli, "PythonRemoteExecClient", _Pinger(False))
    assert cli._exec_editor_busy_refusal("P") is None


def test_gate_can_be_disabled(monkeypatch):
    monkeypatch.setenv("UAP_BUSY_GATE", "0")
    monkeypatch.setattr(cli, "PythonRemoteExecClient",
                        lambda **kw: pytest.fail("gate must not ping when disabled"))
    assert cli._exec_editor_busy_refusal("P") is None


def test_exec_refused_by_the_gate_makes_no_http_call_and_no_exec(monkeypatch, capsys):
    """The point of 17tm467c0tw: a busy editor gets NOTHING from `uap exec`."""
    import argparse
    busy = {"ok": False, "error": "m", "code": "UE_EDITOR_BUSY"}
    monkeypatch.setattr(cli, "_exec_editor_busy_refusal", lambda project: busy)
    monkeypatch.setattr(cli, "_rc_call",
                        lambda *a, **k: pytest.fail("an HTTP poll was sent to a busy editor"))
    monkeypatch.setattr(cli, "PythonRemoteExecClient",
                        lambda **kw: pytest.fail("exec must not reach the editor"))
    args = argparse.Namespace(code="print(1)", project="P", defer=False)
    assert cli._exec(args) == 1
    assert "UE_EDITOR_BUSY" in capsys.readouterr().out
