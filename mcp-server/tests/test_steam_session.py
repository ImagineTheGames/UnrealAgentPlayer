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


def _touch_steam_ok():
    p = ss.steam_ok_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="ascii"):
        pass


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
    _touch_steam_ok()
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010), target="standalone", use_steam=True)
    assert r["ok"] and order == ["wait", "spawn"]


class _P:
    pid = 4321
    def poll(self): return None
    def terminate(self): pass
    def kill(self): pass


async def _launch(monkeypatch, **kw):
    seen = {}
    monkeypatch.setenv("UAP_NO_PROJECT_LAUNCH_ARGS", "1")  # hermetic: ignore the machine uap-launch.json
    monkeypatch.setattr(game_mod, "_spawn", lambda port, m, extra, no_vr=True: seen.update(extra=extra) or _P())
    async def _ready(port): return True
    monkeypatch.setattr(game_mod, "_wait_rc_ready", _ready)
    async def _nowait(*a, **k): return {"waited": 0.0, "timed_out": False}
    monkeypatch.setattr(ss, "wait_free", _nowait)
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010), target="standalone", **kw)
    return r, seen


@pytest.mark.asyncio
async def test_game_launch_defaults_to_nosteam(monkeypatch):
    r, seen = await _launch(monkeypatch)
    assert r["ok"] and "-NOSTEAM" in seen["extra"]


@pytest.mark.asyncio
async def test_game_launch_use_steam_refused_without_steam_ok(monkeypatch):
    r, seen = await _launch(monkeypatch, use_steam=True)
    assert not r["ok"] and "steam-ok" in str(r) and "extra" not in seen


@pytest.mark.asyncio
async def test_game_launch_use_steam_allowed_with_steam_ok(monkeypatch):
    _touch_steam_ok()
    r, seen = await _launch(monkeypatch, use_steam=True)
    assert r["ok"] and "-NOSTEAM" not in (seen["extra"] or [])


@pytest.mark.asyncio
async def test_use_steam_strips_nosteam_from_project_defaults(monkeypatch):
    _touch_steam_ok()
    monkeypatch.setattr(game_mod, "project_launch_args", lambda: ["-nosteam", "-foo"])
    r, seen = await _launch(monkeypatch, use_steam=True)
    assert r["ok"] and "-foo" in seen["extra"]
    assert not any(a.lower() == "-nosteam" for a in seen["extra"])
