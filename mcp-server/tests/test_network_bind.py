"""Who the remote-exec client listens to. No real socket: a fake records the calls."""

import socket

import pytest

from unreal_agent_player import transport


class _Sock:
    def __init__(self, *_a):
        self.bound = None
        self.options = {}

    def bind(self, address):
        self.bound = address

    def setsockopt(self, _level, name, value):
        self.options[name] = value


@pytest.fixture
def fake_socket(monkeypatch):
    monkeypatch.setattr(transport.socket, "socket", _Sock)


def test_discovery_socket_default_still_reaches_an_editor_on_any_adapter(fake_socket, monkeypatch):
    monkeypatch.delenv("UAP_MULTICAST_BIND", raising=False)
    sock = transport.PythonRemoteExecClient()._make_multicast_socket()
    assert sock.bound[0] == "0.0.0.0"
    assert socket.IP_MULTICAST_IF not in sock.options


def test_discovery_socket_follows_the_local_interface_setting(fake_socket, monkeypatch):
    monkeypatch.setenv("UAP_MULTICAST_BIND", "127.0.0.1")
    sock = transport.PythonRemoteExecClient()._make_multicast_socket()
    assert sock.bound[0] == "127.0.0.1"
    assert sock.options[socket.IP_MULTICAST_IF] == socket.inet_aton("127.0.0.1")


def test_the_suite_refuses_a_network_bind():
    with socket.socket() as s, pytest.raises(RuntimeError):
        s.bind(("0.0.0.0", 0))
