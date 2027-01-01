"""`uap asset rename --instance <game client>` is refused up front [17tm467n6v4].

Rename is editor-only Python. It used to be sent over remote-exec to whatever process the selector
named, a `-game` client included.
"""
import json

import pytest

from unreal_agent_player import cli


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Every script handed to remote-exec. The real _run_parsed and _asset run."""
    calls = []
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.delenv("UAP_INSTANCE", raising=False)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_keepalive_lease", lambda *a, **k: None)
    # The lease / machine-lock bookkeeping is not under test and would touch this workstation.
    monkeypatch.setattr(cli, "_guard_fast", lambda *a, **k: {})
    monkeypatch.setattr(cli, "_run_under_machine_lock", lambda args, *a, **k: args.func(args))
    monkeypatch.setattr(cli._packaged_scan, "scan_packaged_clients", lambda: [])
    return calls


def _processes(monkeypatch, sent, *roles):
    nodes = [{"role": role, "pid": 123 + i,
              "cmdline": "UnrealEditor.exe -game" if role == "game" else "UnrealEditor.exe"}
             for i, role in enumerate(roles)]

    class FakeRemoteExec:
        def __init__(self, *a, **k):
            pass

        def _matches_project(self, n):
            return True

        def _matches_instance(self, n):
            return True

        def list_nodes(self):
            return nodes

        def exec_python(self, code, **k):
            sent.append(code)
            return {"success": True, "output": []}

    monkeypatch.setattr(cli, "PythonRemoteExecClient", FakeRemoteExec)


def _rename(capsys, instance):
    rc = cli.main(["asset", "rename", "/Game/A/Old", "/Game/A/New", "--instance", instance])
    return rc, json.loads(capsys.readouterr().out)


def test_rename_on_a_game_client_is_refused_and_nothing_is_sent(sent, monkeypatch, capsys):
    _processes(monkeypatch, sent, "game")
    rc, body = _rename(capsys, "pid:123")
    assert rc == 1 and body["ok"] is False
    assert "needs an editor" in body["error"]
    assert sent == []


def test_rename_on_a_packaged_client_is_refused_and_nothing_is_sent(sent, monkeypatch, capsys):
    _processes(monkeypatch, sent)  # a packaged client never answers discovery
    monkeypatch.setattr(cli._packaged_scan, "select_packaged",
                        lambda rows, sel: [{"pid": 555, "port": 30200}])
    rc, body = _rename(capsys, "pid:555")
    assert rc == 1 and body["ok"] is False
    assert "needs an editor" in body["error"]
    assert sent == []


def test_rename_of_a_named_editor_is_still_sent(sent, monkeypatch, capsys):
    _processes(monkeypatch, sent, "editor")
    _rename(capsys, "pid:123")
    assert len(sent) == 1
