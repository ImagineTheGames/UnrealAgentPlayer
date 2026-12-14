import json
from pathlib import Path

import pytest

from unreal_agent_player.errors import ErrorCode
from unreal_agent_player.reporting import session as sess_mod
from unreal_agent_player.tools.report import (
    report_assert,
    report_finish,
    report_start,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setattr("webbrowser.open", lambda *a, **k: True)
    sess_mod.clear_active()
    yield
    sess_mod.clear_active()


@pytest.mark.asyncio
async def test_start_opens_session():
    r = await report_start(rc=None, py_exec=None, task="T")
    assert r["ok"] is True
    assert Path(r["run_dir"]).exists()
    assert sess_mod.active() is not None


@pytest.mark.asyncio
async def test_assert_without_session_errors():
    r = await report_assert(rc=None, py_exec=None, label="x", passed=True)
    assert r["ok"] is False
    assert r["error"]["code"] == ErrorCode.REPORT_NO_SESSION.value


@pytest.mark.asyncio
async def test_finish_writes_html_and_clears():
    await report_start(rc=None, py_exec=None, task="T", requires_screenshot=False)
    await report_assert(rc=None, py_exec=None, label="moved", passed=True, evidence="710u")
    r = await report_finish(rc=None, py_exec=None, verdict="pass", summary="done")
    assert r["ok"] is True
    html_path = Path(r["html"])
    assert html_path.name == "index.html" and html_path.exists()
    assert "moved" in html_path.read_text(encoding="utf-8")
    data = json.loads((html_path.parent / "data.json").read_text(encoding="utf-8"))
    assert data["status"] == "pass"
    assert sess_mod.active() is None


@pytest.mark.asyncio
async def test_finish_bad_verdict_errors():
    await report_start(rc=None, py_exec=None, task="T")
    r = await report_finish(rc=None, py_exec=None, verdict="maybe", summary="")
    assert r["ok"] is False
    assert r["error"]["code"] == ErrorCode.SCHEMA_VALIDATION.value


from unreal_agent_player.baselines import BaselineStore
from unreal_agent_player.registry import register_all
from unreal_agent_player.uia import UIADriver


class _FakeServer:
    """register_all only calls server.list_tools()/call_tool() as decorator
    factories, so a duck-typed fake captures the dispatch handler without
    depending on mcp.Server internals."""
    def __init__(self):
        self.handlers: dict = {}

    def list_tools(self):
        def deco(fn):
            self.handlers["list"] = fn
            return fn
        return deco

    def call_tool(self):
        def deco(fn):
            self.handlers["call"] = fn
            return fn
        return deco


@pytest.mark.asyncio
async def test_dispatch_autocaptures_into_active_session(tmp_path, monkeypatch):
    # An active session should receive a timeline entry for each dispatched tool.
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    sess_mod.clear_active()

    fs = _FakeServer()
    register_all(fs, rc=None, py_exec=None,
                 store=BaselineStore(tmp_path / "b.json"), ui_driver=UIADriver())
    call = fs.handlers["call"]

    await report_start(rc=None, py_exec=None, task="T")
    await call("report_assert", {"label": "x", "passed": True})  # dispatched via wrapper
    s = sess_mod.active()
    tools_called = [c["tool"] for c in s.timeline]
    assert "report_assert" in tools_called


class _FakePie:
    """Stands in for tools.pie: a live PIE, records whether stop was called."""
    def __init__(self):
        self.stopped_calls = 0

    async def pie_status(self, **kw):
        return {"phase": "Playing"}

    async def pie_stop(self, **kw):
        self.stopped_calls += 1
        return {"stopped": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expect_stop", [(False, False), (True, True)])
async def test_finish_stops_pie_only_when_caller_owns_it(monkeypatch, owner, expect_stop):
    from unreal_agent_player.tools import pie as pie_mod
    fake = _FakePie()
    monkeypatch.setattr(pie_mod, "pie_status", fake.pie_status)
    monkeypatch.setattr(pie_mod, "pie_stop", fake.pie_stop)
    monkeypatch.setattr("unreal_agent_player.coordination.pie_ownership",
                        lambda proj, who: {"owner": owner, "reason": "test", "holder": "other"})
    await report_start(rc=None, py_exec=None, task="T", requires_screenshot=False)
    r = await report_finish(rc=object(), py_exec=object(), verdict="pass", summary="s")
    assert r["ok"] is True
    assert fake.stopped_calls == (1 if expect_stop else 0)
    assert r["pie_stopped"] is expect_stop
    assert ("pie_left_running" in r) is (not expect_stop)
