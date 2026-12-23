"""17tm467bnqy: uap waits on a client's own log markers before it closes or terminates it."""
import asyncio

import pytest

from unreal_agent_player import client_shutdown as cs
from unreal_agent_player.errors import ErrorCode
from unreal_agent_player.instances import InstanceRegistry
from unreal_agent_player.tools import game as game_mod

START = "[2026.12.20-02.19.47:924][  1]LogWorld: SeamlessTravel to: /Game/Maps/Map_Hub_PlayField\n"
DONE = "[2026.12.20-02.19.50:001][ 90]LogWorld: Bringing World /Game/Maps/Map_Hub_PlayField up for play (max tick rate 0)\n"
TRANSIT = "LogWorld: Bringing World /Temp/Untitled_1 up for play (max tick rate 0)\n"
BEGIN = "LogExit: Preparing to exit.\n"
END = "LogExit: Exiting.\n"


def test_travel_state():
    assert cs.travel_state("") == "idle"
    assert cs.travel_state("LogInit: x\n") == "idle"
    assert cs.travel_state(START) == "in-flight"
    assert cs.travel_state(START + TRANSIT) == "in-flight"   # transition world is not arrival
    assert cs.travel_state(START + TRANSIT + DONE) == "idle"
    assert cs.travel_state(START + DONE + START) == "in-flight"  # a second travel restarts the wait


def test_shutdown_state():
    assert cs.shutdown_state("") == "none"
    assert cs.shutdown_state(BEGIN) == "running"
    assert cs.shutdown_state(BEGIN + "LogX: y\n" + END) == "done"
    assert cs.shutdown_state(END) == "none"


def _log(dirpath, name, port, extra=""):
    p = dirpath / name
    p.write_text(f"LogInit: Build: x\nLogInit: Command Line: -game -UAPRCPort={port} -NOSTEAM\n{extra}", encoding="utf-8")
    return p


def test_find_client_log_by_port(tmp_path):
    _log(tmp_path, "SchoolsOut_2.log", 30100)
    want = _log(tmp_path, "SchoolsOut_3.log", 30101)
    _log(tmp_path, "SchoolsOut-backup-x.log", 30101)
    assert cs.find_client_log(30101, str(tmp_path)) == str(want)
    assert cs.find_client_log(3010, str(tmp_path)) is None     # prefix of 30100/30101 must not match
    assert cs.find_client_log(None, str(tmp_path)) is None
    assert cs.find_client_log(30101, str(tmp_path / "nope")) is None


class Script:
    """Scripted log: each read returns the next text; process alive until `die_after` reads."""
    def __init__(self, texts, die_after=None):
        self.texts, self.reads, self.die_after = texts, 0, die_after

    def read(self, _p):
        t = self.texts[min(self.reads, len(self.texts) - 1)]
        self.reads += 1
        return t

    def alive(self):
        return self.die_after is None or self.reads < self.die_after


@pytest.mark.asyncio
async def test_settle_waits_for_travel_event_not_time():
    c = Script([START, START + TRANSIT, START + TRANSIT + DONE])
    notes = await cs.settle_before_stop("log", c.alive, poll=0, read=c.read)
    assert notes == ["settle: seamless travel finished"]
    assert c.reads >= 3      # it kept reading until the arrival marker appeared


@pytest.mark.asyncio
async def test_settle_idle_returns_without_waiting():
    c = Script(["LogInit: nothing\n"])
    assert await cs.settle_before_stop("log", c.alive, poll=0, read=c.read) == []
    assert c.reads == 2      # one travel check, one shutdown check


@pytest.mark.asyncio
async def test_settle_waits_for_shutdown_end_marker():
    c = Script([BEGIN, BEGIN, BEGIN, BEGIN + END])
    notes = await cs.settle_before_stop("log", c.alive, poll=0, read=c.read)
    assert notes == ["settle: client finished its own shutdown"]


@pytest.mark.asyncio
async def test_settle_travel_then_shutdown():
    c = Script([START, START, START + DONE + BEGIN, START + DONE + BEGIN, START + DONE + BEGIN + END])
    notes = await cs.settle_before_stop("log", c.alive, poll=0, read=c.read)
    assert notes == ["settle: seamless travel finished", "settle: client finished its own shutdown"]


@pytest.mark.asyncio
async def test_settle_hard_bound_is_fallback():
    c = Script([START])
    notes = await cs.settle_before_stop("log", c.alive, travel_timeout=0.05, poll=0.01, read=c.read)
    assert len(notes) == 1 and notes[0].startswith("settle: TIMEOUT") and "travel" in notes[0]


@pytest.mark.asyncio
async def test_settle_process_exits_by_itself():
    c = Script([START], die_after=3)
    notes = await cs.settle_before_stop("log", c.alive, poll=0, read=c.read)
    assert notes == ["settle: client exited by itself during travel"]


@pytest.mark.asyncio
async def test_settle_no_log_or_dead_never_raises():
    assert await cs.settle_before_stop(None, lambda: True) == ["settle: no client log found, proceeding without waiting"]
    assert await cs.settle_before_stop("log", lambda: False) == []

    def boom(_p):
        raise RuntimeError("x")
    notes = await cs.settle_before_stop("log", lambda: True, read=boom)
    assert notes and notes[0].startswith("settle: error")


class FakeProc:
    def __init__(self):
        self.pid = 4321
        self._alive = True

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self._alive = False


@pytest.mark.asyncio
async def test_game_stop_does_not_terminate_until_travel_done(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "P.uproject"))
    logs = tmp_path / "Saved" / "Logs"
    logs.mkdir(parents=True)
    log = _log(logs, "SchoolsOut_2.log", 30777, START)
    reg = InstanceRegistry(editor_port=30010)
    proc = FakeProc()
    iid = reg.register(port=30777, pid=proc.pid)
    game_mod._track_proc(iid, proc)
    real = cs.settle_before_stop

    async def fast(*a, **k):
        return await real(*a, poll=0.01, **k)
    monkeypatch.setattr(cs, "settle_before_stop", fast)
    task = asyncio.create_task(game_mod.game_stop(registry=reg, instance_id=iid))
    await asyncio.sleep(0.15)
    assert not task.done() and proc.poll() is None      # still waiting: travel in flight
    with open(log, "a", encoding="utf-8") as fh:  # noqa: ASYNC230
        fh.write(DONE)
    r = await asyncio.wait_for(task, 5)
    assert r["ok"] and proc.poll() is not None
    assert r["notes"] == ["settle: seamless travel finished"]
    assert reg.get(iid) is None


@pytest.mark.asyncio
async def test_game_stop_unknown_instance_still_errors():
    r = await game_mod.game_stop(registry=InstanceRegistry(editor_port=30010), instance_id="nope")
    assert not r["ok"] and r["error"]["code"] == ErrorCode.INSTANCE_NOT_FOUND.value
