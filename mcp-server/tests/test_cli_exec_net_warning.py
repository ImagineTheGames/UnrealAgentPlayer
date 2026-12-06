# ruff: noqa: S102, RUF012
"""`uap exec` must never give a silent false multiplayer result (ClickUp 86akjj0k8).

Python run by `uap exec` executes inside FEditorScriptExecutionGuard, so every Server RPC it calls
runs LOCALLY. When the target world is not Standalone, exec / exec-file warn (EXEC_NET_LOCAL) from
the NetMode the client preamble reads in the SAME exec (no extra round trip). `--defer` queues a
console command on the next tick through the plugin's DEFER ticker, which escapes the guard.
"""

import argparse
import json
import sys
import types

import pytest

from unreal_agent_player import cli
from unreal_agent_player import exec_client as xc
from unreal_agent_player.errors import AgentError

from .test_exec_client import _FakeExec, _World, _fake_unreal


class _NetWorld(_World):
    def __init__(self, name, pkg, mode):
        super().__init__(name, pkg)
        self._mode = mode

    def get_net_mode(self):
        return self._mode


def _clients(*modes):
    return {i: _NetWorld("Map", f"/Game/Maps/UEDPIE_{i}_Map", m) for i, m in enumerate(modes)}


@pytest.fixture
def _cli(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(cli, "PythonRemoteExecClient", _FakeExec)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_CLIENT", [None])
    monkeypatch.setattr(cli, "_exec_pie_transition_refusal", lambda *a, **k: None)
    _FakeExec.instances = []

    def install(clients):
        monkeypatch.setitem(sys.modules, "unreal", _fake_unreal(clients))
    return install


def _run_exec(capsys, code="print('hi')"):
    rc = cli._exec(argparse.Namespace(code=code, project=None, instance=None))
    cap = capsys.readouterr()
    return rc, json.loads(cap.out), cap.err


def test_standalone_has_no_warning(_cli, capsys):
    _cli(_clients("Standalone"))
    rc, body, err = _run_exec(capsys)
    assert rc == 0 and "warning" not in body and "warning_code" not in body
    assert body["net_mode"] == "Standalone" and "EXEC_NET" not in err


@pytest.mark.parametrize("mode", ["ListenServer", "Client"])
def test_networked_world_warns_in_json_and_stderr(_cli, capsys, mode):
    _cli(_clients(mode))
    rc, body, err = _run_exec(capsys)
    assert rc == 0 and body["ok"] is True, "warn, do not refuse: the script still runs"
    assert body["warning_code"] == "EXEC_NET_LOCAL"
    assert body["net_mode"] == mode
    w = body["warning"]
    assert "EXEC_NET_LOCAL" in w and mode in w
    assert "this process only" in w and "LOCALLY" in w
    assert "uap input" in w and "uap click" in w and "--defer" in w
    assert "EXEC_NET_LOCAL" in err
    assert "@@UAP" not in json.dumps(body["output"])


def test_exec_file_warns_too(_cli, capsys, tmp_path):
    _cli(_clients("ListenServer", "Client"))
    f = tmp_path / "s.txt"
    f.write_text("print('x')\n", encoding="utf-8")
    rc = cli._exec_file(argparse.Namespace(path=str(f), project=None, instance=None))
    body = json.loads(capsys.readouterr().out)
    assert rc == 0 and body["warning_code"] == "EXEC_NET_LOCAL"


def test_client_one_reports_its_own_mode(_cli, capsys):
    _cli(_clients("ListenServer", "Client"))
    cli._CLIENT[0] = "1"
    _, body, _ = _run_exec(capsys)
    assert body["net_mode"] == "Client" and body["warning_code"] == "EXEC_NET_LOCAL"


def test_level_warning_and_net_warning_are_both_kept(_cli, capsys, monkeypatch):
    _cli(_clients("ListenServer"))
    monkeypatch.setattr(cli, "_exec_level_load_refusal", lambda code: "refusing: level swap. The script was NOT run.")
    rc = cli._exec(argparse.Namespace(code="print(1)", project=None, instance=None, level_guard="warn"))
    body = json.loads(capsys.readouterr().out)
    assert rc == 0 and "WARNING (ran anyway" in body["warning"] and "EXEC_NET_LOCAL" in body["warning"]


# --- fallbacks when the world has no get_net_mode ------------------------------------------

def _lib(**preds):
    ns = types.SimpleNamespace(is_dedicated_server=lambda w: False, is_server=lambda w: True)
    for k, v in preds.items():
        setattr(ns, k, v)
    return ns


def _plain_clients(n):
    return {i: _World("Map", f"/Game/Maps/UEDPIE_{i}_Map") for i in range(n)}


def _fake_with_lib(clients, lib):
    mod = _fake_unreal(clients)
    mod.SystemLibrary = lib
    return mod


@pytest.mark.parametrize("lib,expected", [
    (_lib(is_standalone=lambda w: True), "Standalone"),
    (_lib(is_standalone=lambda w: False), "ListenServer"),
    (_lib(is_server=lambda w: False), "Client"),
    (_lib(is_dedicated_server=lambda w: True), "DedicatedServer"),
])
def test_falls_back_to_system_library_predicates(monkeypatch, lib, expected):
    monkeypatch.setitem(sys.modules, "unreal", _fake_with_lib(_plain_clients(1), lib))
    text = xc.build_client_code("pass", "auto")
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(text, "<t>", "exec"), {})
    _, info, _ = xc.parse_client_output(buf.getvalue().splitlines(keepends=True))
    assert info["net_mode"] == expected


def test_unreadable_mode_single_world_warns_unknown(_cli, capsys):
    _cli(_plain_clients(1))
    _, body, _ = _run_exec(capsys)
    assert body["net_mode"] == "Unknown" and body["warning_code"] == "EXEC_NET_UNKNOWN"


def test_unreadable_mode_multi_client_pie_counts_as_networked(_cli, capsys):
    _cli(_plain_clients(2))
    _, body, _ = _run_exec(capsys)
    assert body["warning_code"] == "EXEC_NET_LOCAL" and "networked" in body["net_mode"]


def test_no_pie_world_no_warning(_cli, capsys):
    _cli({})
    _, body, _ = _run_exec(capsys)
    assert "warning" not in body


def test_net_warning_helper():
    assert xc.net_warning(None) is None and xc.net_warning("Standalone") is None
    assert xc.net_warning("DedicatedServer")[0] == "EXEC_NET_LOCAL"


# --- --defer -------------------------------------------------------------------------------

@pytest.fixture
def _rc(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_CLIENT", [None])
    monkeypatch.setattr(cli, "_missing_arg", lambda *a, **k: None)
    calls = []

    def fake_rc(func, params, project=None):
        calls.append((func, params))
        return "deferred on client 0 (Map): " + params["Command"]
    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    return calls


def _defer(capsys, code):
    rc = cli._exec(argparse.Namespace(code=code, project=None, instance=None, defer=True))
    return rc, json.loads(capsys.readouterr().out)


def test_defer_sends_console_defer_to_host_by_default(_rc, capsys):
    rc, body = _defer(capsys, "ke BP_Item_C_0 Grab")
    assert rc == 0 and body["deferred"] is True
    assert _rc == [("ExecuteConsoleCommand", {"Command": "DEFER ke BP_Item_C_0 Grab", "Client": "0"})]


def test_defer_honours_client_and_does_not_double_the_prefix(_rc, capsys):
    cli._CLIENT[0] = "1"
    _defer(capsys, "DEFER ke X Y")
    assert _rc[0][1] == {"Command": "DEFER ke X Y", "Client": "1"}


@pytest.mark.parametrize("code", ["import unreal\nunreal.log('x')", "print('a')", "unreal.EditorLevelLibrary.x()", ""])
def test_defer_refuses_python_and_sends_nothing(_rc, capsys, code):
    rc, body = _defer(capsys, code)
    assert rc == 1 and body["ok"] is False and _rc == []


def test_defer_error_from_plugin_is_not_ok(_rc, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: "ERROR: no client 3")
    rc, body = _defer(capsys, "stat fps")
    assert rc == 1 and body["ok"] is False and "no client 3" in body["error"]


def test_defer_flag_is_registered_on_exec_only():
    p = cli.build_parser() if hasattr(cli, "build_parser") else None
    if p is None:
        pytest.skip("no build_parser")
    assert p.parse_args(["exec", "--defer", "stat fps"]).defer is True


def test_agent_error_importable():
    assert issubclass(AgentError, Exception)
