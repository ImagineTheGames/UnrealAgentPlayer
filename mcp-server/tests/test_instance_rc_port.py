"""Packaged Steam client with -UAPRCPort is reachable by port (17tm467d432).

A packaged build has no PythonScriptPlugin, so it never answers the UDP remote-exec discovery
that `uap instances` and --instance pid:/substring selectors use. `--instance port:<n>` asks the
RC port directly; `uap instances` lists RC listeners found by port.
"""

import argparse
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.transport import PythonRemoteExecClient


def test_port_selector_resolves_a_listening_client(monkeypatch):
    monkeypatch.setattr(cli, "_probe_rc_port", lambda p, timeout=0.5: p == 30131)
    # Discovery must not be needed at all.
    monkeypatch.setattr(PythonRemoteExecClient, "list_nodes",
                        lambda self: pytest.fail("port: must not use UDP discovery"))
    t = cli._resolve_instance_target("port:30131", "SchoolsOut")
    assert t == {"port": 30131, "preset": "UAP_RuntimePreset", "pid": None, "role": "game"}


def test_port_selector_refuses_a_dead_port(monkeypatch):
    monkeypatch.setattr(cli, "_probe_rc_port", lambda p, timeout=0.5: False)
    with pytest.raises(AgentError) as e:
        cli._resolve_instance_target("port:30131", None)
    assert e.value.code is ErrorCode.INSTANCE_NOT_FOUND
    assert "-UAPRCPort=30131" in e.value.message


def test_port_selector_rejects_garbage(monkeypatch):
    with pytest.raises(AgentError) as e:
        cli._resolve_instance_target("port:abc", None)
    assert e.value.code is ErrorCode.INSTANCE_NOT_FOUND


def test_pid_miss_points_at_port_selector(monkeypatch):
    monkeypatch.setattr(PythonRemoteExecClient, "list_nodes", lambda self: [])
    with pytest.raises(AgentError) as e:
        cli._resolve_instance_target("pid:63072", None)
    assert "port:<n>" in e.value.message


def test_instances_lists_rc_only_listeners(monkeypatch, capsys):
    monkeypatch.setenv("UAP_RC_PORTS", "30130-30132")
    monkeypatch.setattr(cli, "_probe_rc_port", lambda p, timeout=0.5: p == 30131)
    monkeypatch.setattr(PythonRemoteExecClient, "list_nodes", lambda self: [])
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    cli._instances(argparse.Namespace(project=None))
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["rc_listeners"] == [{"port": 30131, "select_with": "port:30131"}]


def test_scan_ports_parsing(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORTS", "30010, 30100-30102,bad")
    assert cli._rc_port_scan_ports() == [30010, 30100, 30101, 30102]
    monkeypatch.delenv("UAP_RC_PORTS")
    assert cli._rc_port_scan_ports()[0] == 30100
