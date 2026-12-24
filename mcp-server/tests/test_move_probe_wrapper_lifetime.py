"""`uap actor teleport`, `uap pawn teleport` and `uap pawn place` share `xr_reach._COMMON` and must
follow the same wrapper-lifetime rule as `uap xr reach` (see test_xr_reach_wrapper_lifetime.py):
every unreal wrapper lives in one function frame, only plain values leave it, so refcounting frees
them with the cyclic collector OFF and the exec namespace holds no unreal-typed value."""

from __future__ import annotations

import contextlib
import gc
import io
import sys
import types
import weakref

import pytest

from tests.test_xr_reach_wrapper_lifetime import _W, _probe_json, _unreal_names
from unreal_agent_player import actor_move, pawn_move

LIVE: list = []


class Vector(_W):
    def __init__(self, x=0.0, y=0.0, z=0.0):
        super().__init__()
        LIVE.append(weakref.ref(self))
        self.x, self.y, self.z = x, y, z


class Rotator(_W):
    def __init__(self, roll=0.0, pitch=0.0, yaw=0.0):
        super().__init__()
        LIVE.append(weakref.ref(self))
        self.roll, self.pitch, self.yaw = roll, pitch, yaw


class _Outer:
    def get_name(self):
        return "UEDPIE_0_L_Test"

    def get_path_name(self):
        return "/Game/UEDPIE_0_L_Test"


class World(_W):
    def get_outer(self):
        return _Outer()

    def get_name(self):
        return "L_Test"


class Ctl(_W):
    def stop_movement(self):
        pass

    def set_control_rotation(self, _r):
        pass


class Mover(_W):
    def __init__(self, name="BP_Mover_C_0"):
        super().__init__()
        LIVE.append(weakref.ref(self))
        self._n, self._loc, self._ctl = name, Vector(1.0, 2.0, 3.0), Ctl()

    def get_name(self):
        return self._n

    def get_fname(self):
        return self._n

    def get_class(self):
        return types.SimpleNamespace(get_name=lambda: "BP_Mover_C")

    def get_actor_location(self):
        return Vector(self._loc.x, self._loc.y, self._loc.z)

    def get_actor_rotation(self):
        return Rotator()

    def teleport(self, dest, _rot):
        self._loc = Vector(dest.x, dest.y, dest.z)
        return True

    def get_controller(self):
        return self._ctl

    def get_component_by_class(self, _c):
        return None

    def get_local_role(self):
        return "AUTH"


def _fake_unreal(mover):
    u = types.ModuleType("unreal")
    u.Actor, u.Vector, u.Rotator = Mover, Vector, Rotator
    u.MovementComponent = object
    u.NetRole = types.SimpleNamespace(ROLE_AUTHORITY="AUTH")
    u.log = lambda *_a: None
    u.find_object = lambda outer, name: (
        "level" if name == "PersistentLevel" else mover if name.endswith(mover.get_name()) else None)
    u.GameplayStatics = types.SimpleNamespace(
        get_player_controller=lambda w, i: mover._ctl, get_all_actors_of_class=lambda w, c: [mover])
    mover._ctl.get_controlled_pawn = lambda: mover
    return u


def _run(code):
    mover = Mover()
    saved = sys.modules.get("unreal")
    sys.modules["unreal"] = _fake_unreal(mover)
    ns = {"UAP_WORLD": World(), "__name__": "__main__"}
    out = io.StringIO()
    LIVE.clear()
    was = gc.isenabled()
    gc.disable()
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(code, "<probe>", "exec"), ns)  # noqa: S102
        return ns, out.getvalue(), mover
    finally:
        if was:
            gc.enable()
        if saved is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = saved


@pytest.mark.parametrize("code", [
    actor_move.teleport_code("BP_Mover_C_0", 100.0, 200.0, 300.0, 45.0),
    actor_move.teleport_code("BP_Mover_C_0", None, None, 50.0),
    pawn_move.teleport_code(100.0, 200.0, 300.0, 45.0),
    pawn_move.place_code("BP_Mover_C_0", 150.0, 90.0),
], ids=["actor-teleport", "actor-teleport-partial", "pawn-teleport", "pawn-place"])
def test_move_probe_leaves_no_unreal_wrapper_behind(code):
    ns, text, mover = _run(code)
    res = _probe_json(text)
    assert res["ok"] is True, res
    assert _unreal_names(ns) == [], "module-level wrappers outlive the probe"
    held = {id(mover), id(mover._ctl), id(mover._loc)}
    leaked = [r() for r in LIVE if r() is not None and id(r()) not in held]
    assert leaked == [], (
        f"probe leaked {len(leaked)} wrapper(s): {[type(o).__name__ for o in leaked]}")
    assert ns["_FA_CACHE"] == {}
    assert ns["_pawn"] is None and ns["_pc"] is None and ns["_w"] is None


def test_move_probe_results_are_plain_json_values():
    _ns, text, mover = _run(actor_move.teleport_code("BP_Mover_C_0", 100.0, 200.0, 300.0))
    res = _probe_json(text)
    assert res["to"] == [100.0, 200.0, 300.0] and res["from"] == [1.0, 2.0, 3.0]
    assert mover._loc.x == 100.0
    _ns, text, _m = _run(pawn_move.teleport_code(7.0, 8.0, 9.0))
    assert _probe_json(text)["to"] == [7.0, 8.0, 9.0]


def test_refusal_paths_are_still_emitted_and_clean_up(monkeypatch):
    # No matching actor: ok false with an error, and still no wrapper left behind.
    code = actor_move.teleport_code("Nope_9", 1.0, 2.0, 3.0)
    ns, text, _m = _run(code.replace("_lookup(_spec)", "[]"))
    res = _probe_json(text)
    assert res["ok"] is False and "no actor matches" in res["error"]
    assert _unreal_names(ns) == [] and ns["_w"] is None


def test_actor_probe_that_raises_leaves_no_wrapper_in_the_namespace():
    # A script error mid-move used to strand _hits/_act in the shared exec namespace.
    mover = Mover()
    mover.teleport = lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))
    saved = sys.modules.get("unreal")
    sys.modules["unreal"] = _fake_unreal(mover)
    ns = {"UAP_WORLD": World(), "__name__": "__main__"}
    try:
        with contextlib.redirect_stdout(io.StringIO()), pytest.raises(RuntimeError):
            exec(compile(actor_move.teleport_code("BP_Mover_C_0", 1.0, 2.0, 3.0), "<probe>", "exec"), ns)  # noqa: S102
    finally:
        if saved is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = saved
    assert _unreal_names(ns) == [] and ns["_w"] is None
