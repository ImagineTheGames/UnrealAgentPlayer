# ruff: noqa: S102
"""`uap exec` must show on the in-viewport overlay [17tm466grrv].

Remote exec has no engine hook, so the exec wrapper calls the plugin's NoteActivity itself on
entry and exit. Exercised against the same fake `unreal` the client-world tests use.
"""

import contextlib
import io
import sys

import pytest

from unreal_agent_player import exec_client as xc

from .test_exec_client import _fake_unreal, _two_clients


def _run(code, monkeypatch, *, note=None, stamp=True, clients=None):
    calls: list = []
    fake = _fake_unreal(_two_clients() if clients is None else clients)

    class _UAPAgentSubsystem:
        def note_activity(self, verb, detail, begin):
            if note:
                note()
            calls.append((verb, begin))

    fake.UAPAgentSubsystem = _UAPAgentSubsystem
    fake.log_calls = calls
    monkeypatch.setitem(sys.modules, "unreal", fake)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(xc.build_client_code(code, "auto", stamp=stamp), "<t>", "exec"), {})
    return calls, buf.getvalue()


def test_stamp_brackets_the_script(monkeypatch):
    calls, out = _run("print('during', unreal.log_calls)", monkeypatch)
    assert "during [('exec', True)]" in out
    assert calls == [("exec", True), ("exec", False)]


def test_editor_only_script_is_stamped(monkeypatch):
    calls, _ = _run("pass", monkeypatch, clients={})
    assert calls == [("exec", True), ("exec", False)]


def test_stamp_is_closed_when_the_script_raises(monkeypatch):
    seen: list = []
    with pytest.raises(RuntimeError):
        _run("raise RuntimeError('x')", monkeypatch, note=lambda: seen.append(1))
    assert len(seen) == 2


def test_failing_stamp_never_fails_the_script(monkeypatch):
    def boom():
        raise RuntimeError("no overlay")

    calls, out = _run("print('ran')", monkeypatch, note=boom)
    assert "ran" in out
    assert calls == []


def test_older_plugin_without_the_verb_still_runs(monkeypatch):
    monkeypatch.setitem(sys.modules, "unreal", _fake_unreal({}))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(xc.build_client_code("print('ran')", "auto", stamp=True), "<t>", "exec"), {})
    assert "ran" in buf.getvalue()


def test_other_wrapper_users_are_not_stamped(monkeypatch):
    calls, _ = _run("pass", monkeypatch, stamp=False)
    assert calls == []
