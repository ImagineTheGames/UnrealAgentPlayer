"""MCP `pie_start` records who owns the session, so MCP `report_finish` can stop it (17tm467jr9b).

Only the CLI recorded the PIE session, so an MCP agent with no exclusive lease got
`pie_left_running` for its OWN PIE. These drive the real tools against a fake editor; ownership is
NOT mocked.
"""
import asyncio
import time

import pytest

from unreal_agent_player import coordination as co
from unreal_agent_player.reporting import session as sess_mod
from unreal_agent_player.tools.pie import pie_start, pie_stop
from unreal_agent_player.tools.report import report_finish, report_start

PROJECT = "McpProj"


class Editor:
    """One object for both channels: Python starts/stops PIE, RemoteControl reads the phase."""

    def __init__(self):
        self.phase = "NotPlaying"
        self.stops = 0

    def exec_python(self, code, unattended=True):
        if "request_begin_play" in code:
            self.phase = "Playing"
        if "stop_pie()" in code:
            self.phase = "NotPlaying"
            self.stops += 1
        return {"result": "success", "output": []}

    async def call_function(self, path, name, parameters=None):
        return {"ReturnValue": self.phase if name == "GetPIEPhase" else 1.0}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_PROJECT", PROJECT)
    monkeypatch.setenv("UAP_AGENT_ID", "mcp-agent")
    sess_mod.clear_active()
    yield
    sess_mod.clear_active()


async def _finish(editor, project=None):
    await report_start(task="T", project=project, requires_screenshot=False)
    return await report_finish(rc=editor, py_exec=editor, verdict="pass", summary="s")


@pytest.mark.asyncio
@pytest.mark.parametrize("report_project", [None, PROJECT, "a free-text report label"])
async def test_start_then_finish_stops_the_callers_own_pie(report_project):
    ed = Editor()
    assert (await pie_start(rc=ed, py_exec=ed))["playing"] is True
    r = await _finish(ed, report_project)
    assert "pie_left_running" not in r, r.get("pie_left_running")
    assert r["pie_stopped"] is True and ed.phase == "NotPlaying"


@pytest.mark.asyncio
async def test_unpinned_server_still_owns_its_pie(monkeypatch):
    monkeypatch.delenv("UAP_PROJECT")
    monkeypatch.delenv("UAP_UPROJECT", raising=False)
    ed = Editor()
    await pie_start(rc=ed, py_exec=ed)
    r = await _finish(ed, "some label")
    assert r["pie_stopped"] is True


@pytest.mark.asyncio
async def test_pie_stop_clears_the_record():
    ed = Editor()
    await pie_start(rc=ed, py_exec=ed)
    await pie_stop(rc=ed, py_exec=ed)
    assert co.status(PROJECT)["pie_session"] is None
    ed.phase = "Playing"                     # somebody else presses Play
    r = await _finish(ed)
    assert r["pie_stopped"] is False and "pie_left_running" in r
    assert ed.phase == "Playing"


@pytest.mark.asyncio
async def test_start_over_a_running_pie_does_not_claim_it():
    ed = Editor()
    ed.phase = "Playing"                     # a human's, or another agent's
    await pie_start(rc=ed, py_exec=ed)
    r = await _finish(ed)
    assert "pie_left_running" in r and ed.stops == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["orphan", "lease_ttl"])
async def test_the_reaper_leaves_an_mcp_session_alone(monkeypatch, cause):
    """MCP calls do not count as uap activity, so an mcp session looks idle while it is being
    driven. Recording its owner must not hand it to the stale-PIE reaper."""
    ed = Editor()
    await pie_start(rc=ed, py_exec=ed)
    stopped = []
    monkeypatch.setenv("UAP_PIE_REAP_IDLE", "0")
    monkeypatch.setattr(co, "_pie_session_probe",
                        lambda p: {"in_progress": True, "started_at": started})
    monkeypatch.setattr(co, "_pie_stopper", lambda p: stopped.append(p) or {"stopped": True})
    started = time.time()
    if cause == "lease_ttl":
        state = co._load(PROJECT)
        state["pending_reap"] = {"agent": "mcp-agent", "evicted_at": started, "attempted_at": 0.0}
        co._save(PROJECT, state)
    await asyncio.sleep(0.05)
    co.reap_stale_pie(PROJECT)
    assert not stopped
    assert co.status(PROJECT)["pie_session"]["agent"] == "mcp-agent"
