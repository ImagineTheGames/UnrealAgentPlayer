"""A target editor that dies mid-call is reported as dead, not as busy or "remote exec off"
(ClickUp 17tm466fqyb).

No multicast and no editor: discovery is stubbed, the command connection is real loopback TCP,
and a throwaway child process stands in for the editor's pid.
"""

import json
import socket
import subprocess
import sys
import threading

import pytest

from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.transport import PythonRemoteExecClient


@pytest.fixture
def editor_process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc
    proc.kill()
    proc.wait()


class _Mcast:
    """Stands in for the discovery socket; `on_open(port)` plays the editor."""

    def __init__(self, on_open):
        self.on_open = on_open
        self.thread = None

    def sendto(self, raw, _dest):
        msg = json.loads(raw.decode("utf-8"))
        if msg["type"] == "open_connection" and self.thread is None:
            self.thread = threading.Thread(
                target=self.on_open, args=(msg["data"]["command_port"],), daemon=True)
            self.thread.start()

    def close(self):
        pass


def _client(monkeypatch, pid, on_open, **kw):
    client = PythonRemoteExecClient(**kw)
    node = {"node": "n1", "pid": pid, "role": "editor", "project": "/fake/Fake.uproject"}
    mcast = _Mcast(on_open)
    monkeypatch.setattr(client, "_make_multicast_socket", lambda: mcast)
    monkeypatch.setattr(client, "_cached_node", lambda: dict(node))
    monkeypatch.setattr(client, "_ping_node", lambda *a: True)
    monkeypatch.setattr(client, "DEAD_EDITOR_WAIT", 2.0)
    return client


def _take_command_then_close(port, proc=None):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
        conn.recv(65536)
        if proc is not None:
            proc.kill()
            proc.wait()


def _assert_died(err, pid):
    assert err.code is ErrorCode.UE_EDITOR_DIED
    assert err.recoverable is False
    assert str(pid) in err.message
    assert "Saved/Crashes" in err.message
    assert "Remote Execution" not in (err.retry_hint or "")


def test_editor_that_dies_running_the_command_is_reported_dead(monkeypatch, editor_process):
    client = _client(monkeypatch, editor_process.pid,
                     lambda port: _take_command_then_close(port, editor_process))
    with pytest.raises(AgentError) as err:
        client.exec_python("print('x')")
    _assert_died(err.value, editor_process.pid)
    assert "may have" in err.value.message           # the command had been delivered


def test_editor_that_dies_before_connecting_back_is_not_remote_exec_off(monkeypatch,
                                                                        editor_process):
    def die(_port):
        editor_process.kill()
        editor_process.wait()

    client = _client(monkeypatch, editor_process.pid, die)
    with pytest.raises(AgentError) as err:
        client.exec_python("print('x')")
    _assert_died(err.value, editor_process.pid)
    assert "may have" not in err.value.message       # nothing was ever delivered


def test_a_live_editor_that_drops_the_connection_keeps_may_have_run(monkeypatch,
                                                                    editor_process):
    client = _client(monkeypatch, editor_process.pid, _take_command_then_close)
    monkeypatch.setattr(client, "DEAD_EDITOR_WAIT", 0.2)
    with pytest.raises(AgentError) as err:
        client.exec_python("print('x')")
    assert err.value.code is ErrorCode.UE_EXEC_MAY_HAVE_RUN
