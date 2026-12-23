"""A call made after the editor is already gone says no editor is running, not "enable Remote
Execution" (ClickUp 17tm467j9fp).

No multicast and no editor: discovery answers nothing and the process list is faked.
"""

import pytest

from unreal_agent_player import coordination, window_capture
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.transport import PythonRemoteExecClient

EDITOR = "UnrealEditor.exe"
MINE = r'UnrealEditor.exe "D:\Work\Mine\Mine.uproject"'
OTHER = r'UnrealEditor.exe "D:\Work\Other\Other.uproject"'


class _Silent:
    def close(self):
        pass


def _processes(monkeypatch, *procs):
    """procs: (exe name, command line or None when unreadable)."""
    monkeypatch.delenv("UAP_EDITOR_LIVENESS", raising=False)
    monkeypatch.delenv("UAP_UPROJECT", raising=False)
    table = dict(enumerate(procs, start=100))
    monkeypatch.setattr(coordination, "_enumerate_processes",
                        lambda: [(pid, name) for pid, (name, _) in table.items()])
    monkeypatch.setattr(window_capture, "_process_info",
                        lambda pid: (table[pid][0], table[pid][1]))


def _call(monkeypatch, project="Mine", **kw):
    client = PythonRemoteExecClient(node_project_substr=project, **kw)
    monkeypatch.setattr(client, "_make_multicast_socket", _Silent)
    monkeypatch.setattr(client, "_cached_node", lambda: None)
    monkeypatch.setattr(client, "_discover_nodes", lambda *a: [])
    with pytest.raises(AgentError) as err:
        client.exec_python("print('x')")
    return err.value


def _assert_not_running(err):
    assert err.code is ErrorCode.UE_EDITOR_NOT_RUNNING
    assert err.recoverable is False
    assert "No editor" in err.message
    assert "Saved/Logs" in err.message and "Saved/Crashes" in err.message
    assert "Remote Execution" not in err.message + (err.retry_hint or "")


def _assert_todays_message(err):
    assert err.code is ErrorCode.UE_REMOTE_EXEC_OFF
    assert err.message == "No Unreal node answered Python Remote Execution ping."
    assert "Enable Remote Execution" in err.retry_hint


def test_no_editor_process_is_reported_as_not_running(monkeypatch):
    _processes(monkeypatch, ("explorer.exe", "explorer.exe"))
    _assert_not_running(_call(monkeypatch))


def test_only_another_projects_editor_is_still_not_running(monkeypatch):
    _processes(monkeypatch, (EDITOR, OTHER))
    _assert_not_running(_call(monkeypatch))


def test_a_game_client_is_not_an_editor(monkeypatch):
    _processes(monkeypatch, (EDITOR, MINE + " -game"))
    _assert_not_running(_call(monkeypatch))


def test_no_project_pinned_and_no_editor_at_all(monkeypatch):
    _processes(monkeypatch)
    _assert_not_running(_call(monkeypatch, project=None))


@pytest.mark.parametrize("procs", [
    [(EDITOR, MINE)],                                       # running, remote exec off
    [("UnrealEditor-Win64-DebugGame.exe", MINE)],
    [(EDITOR, None)],                                       # unreadable: might be this project's
    [(EDITOR, "UnrealEditor.exe")],                         # opened through the project browser
])
def test_a_live_or_unidentified_editor_keeps_todays_message(monkeypatch, procs):
    _processes(monkeypatch, *procs)
    _assert_todays_message(_call(monkeypatch))


def test_a_failed_process_list_keeps_todays_message(monkeypatch):
    _processes(monkeypatch)

    def boom():
        raise OSError("no snapshot")

    monkeypatch.setattr(coordination, "_enumerate_processes", boom)
    _assert_todays_message(_call(monkeypatch))


def test_a_client_instance_selector_keeps_todays_message(monkeypatch):
    _processes(monkeypatch)
    _assert_todays_message(_call(monkeypatch, node_instance="Context_2"))


def test_the_message_names_the_pinned_projects_folders(monkeypatch, tmp_path):
    _processes(monkeypatch)
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "Mine.uproject"))
    err = _call(monkeypatch)
    assert str(tmp_path / "Saved" / "Crashes") in err.message
    assert str(tmp_path / "Saved" / "Logs") in err.message


def test_another_projects_folders_are_not_named(monkeypatch, tmp_path):
    _processes(monkeypatch)
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "Other.uproject"))
    assert str(tmp_path) not in _call(monkeypatch).message
