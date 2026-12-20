"""Crash-risk patterns from the uapscan2 audit (ClickUp 17tm467hj4r): whole-actor scans and
actor/world wrappers left as globals in the shared remote-exec namespace."""
import contextlib
import io
import json
import sys
import types

import pytest

from unreal_agent_player import actor_move
from unreal_agent_player.errors import AgentError
from unreal_agent_player.tools import actor as actor_tools
from unreal_agent_player.tools.pie import _pause_code, pie_pause, pie_resume, pie_start


class FakePy:
    def __init__(self):
        self.calls = []

    def exec_python(self, code, unattended=True):
        self.calls.append(code)
        return {"result": "success", "output": []}


def test_teleport_probe_has_no_whole_actor_scan_and_clears_refs():
    code = actor_move.teleport_code("BP_Janitor_C", 1, 2, 3)
    compile(code, "probe", "exec")
    # _COMMON._find_actor (xr_reach.py, fixed on another branch) still scans; the teleport's own
    # parts must not.
    assert "get_all_actors_of_class(_w, _u.Actor)" not in actor_move._TELEPORT + actor_move._LOOKUP
    assert "find_object" in code and "_lookup(" in code
    assert "_hits = _act = _ctl = _mc = _w = _pc = _pawn = None" in code


def _fake_unreal(n_actors):
    u = types.ModuleType("unreal")

    class Name(str):
        pass

    class Vec:
        x = y = z = 1.0

    class Cls:
        def get_name(self):
            return "BP_Door_C"

        def get_path_name(self):
            return "/Script/BP_Door_C"

    class Act:
        def __init__(self, n):
            self.n = n
            self.tags = []

        def get_class(self):
            return Cls()

        def get_path_name(self):
            return "/Game/M.M:PersistentLevel." + self.n

        def get_actor_location(self):
            return Vec()

        def get_name(self):
            return self.n

    class Lib:
        @staticmethod
        def get_all_level_actors():
            return [Act("A%d" % i) for i in range(n_actors)]

    u.Name = Name
    u.EditorLevelLibrary = Lib
    return u


def test_actor_find_runs_in_private_scope_and_caps(monkeypatch):
    cap = actor_tools.FIND_RESULT_CAP
    monkeypatch.setitem(sys.modules, "unreal", _fake_unreal(cap + 7))
    code = actor_tools._FIND_TEMPLATE.format(cls=None, tag=None, pattern=None, cap=cap)
    ns = {}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(code, "find", "exec"), ns)
    body = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert len(body["actors"]) == cap
    assert body["truncated"] is True and body["total"] == cap + 7
    leaked = {k for k in ns if not k.startswith("__")} - {"json", "unreal", "re"}
    assert leaked == set()


@pytest.mark.asyncio
async def test_actor_find_reports_truncation():
    class Py:
        def exec_python(self, code, unattended=True):
            return {"result": "success", "output": [{"type": "Info", "output": json.dumps(
                {"actors": [], "total": 900, "truncated": True}) + "\n"}]}

    res = await actor_tools.actor_find(rc=None, py_exec=Py())
    assert res["truncated"] is True and res["total"] == 900


def test_pause_code_leaves_no_world_global():
    for flag in (True, False):
        code = _pause_code(flag)
        compile(code, "p", "exec")
        assert "set_game_paused(w, %r)" % flag in code
        assert "\nw = " not in "\n" + code and "def _uap_pause" in code


@pytest.mark.asyncio
async def test_pause_resume_use_private_scope():
    class Rc:
        async def call_function(self, *a, **k):
            return {"ReturnValue": "Paused"}

    py = FakePy()
    await pie_pause(rc=Rc(), py_exec=py)
    await pie_resume(rc=Rc(), py_exec=py)
    assert len(py.calls) == 2
    assert all("def _uap_pause" in c and "\nw = " not in "\n" + c for c in py.calls)


@pytest.mark.asyncio
async def test_pie_start_refuses_map_path():
    py = FakePy()
    with pytest.raises(AgentError) as ei:
        await pie_start(rc=None, py_exec=py, map_path="/Game/Maps/X")
    assert "uap level open" in str(ei.value)
    assert py.calls == []
