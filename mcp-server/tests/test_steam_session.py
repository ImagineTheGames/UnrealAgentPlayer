import os
import time

import pytest

from unreal_agent_player import steam_session as ss
from unreal_agent_player.instances import InstanceRegistry
from unreal_agent_player.tools import game as game_mod


def _write_flag(age_s=0.0):
    p = ss.flag_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="ascii") as fh:
        fh.write("holder=Frame leg\r\n")
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_absent_and_stale_flag_are_free():
    assert ss.fresh_flag() is None
    _write_flag(age_s=11 * 60)
    assert ss.fresh_flag() is None


def test_fresh_flag_reports_holder():
    _write_flag(age_s=60)
    assert "holder=Frame leg" in ss.fresh_flag()


@pytest.mark.asyncio
async def test_wait_returns_when_flag_removed():
    p = _write_flag()
    n = {"c": 0}
    async def sleep(_s):
        n["c"] += 1
        if n["c"] == 3:
            os.remove(p)
    logs = []
    r = await ss.wait_free("t", 600, 5, sleep, logs.append)
    assert r == {"waited": 15.0, "timed_out": False} and len(logs) == 2


@pytest.mark.asyncio
async def test_wait_is_bounded_then_proceeds():
    _write_flag()
    async def sleep(_s): _write_flag()      # holder keeps refreshing
    logs = []
    r = await ss.wait_free("t", 20, 5, sleep, logs.append)
    assert r["timed_out"] and r["waited"] == 20.0 and "proceeding anyway" in logs[-1]


@pytest.mark.asyncio
async def test_game_launch_waits_for_flag(monkeypatch):
    p = _write_flag()
    order = []
    async def fake_wait(who="", **kw):
        order.append("wait"); os.remove(p); return {"waited": 5.0, "timed_out": False}
    monkeypatch.setattr(ss, "wait_free", fake_wait)
    class P:
        pid = 4321
        def poll(self): return None
        def terminate(self): pass
        def kill(self): pass
    monkeypatch.setattr(game_mod, "_spawn", lambda *a, **k: order.append("spawn") or P())
    async def _ready(port): return True
    monkeypatch.setattr(game_mod, "_wait_rc_ready", _ready)
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010), target="standalone")
    assert r["ok"] and order == ["wait", "spawn"]
