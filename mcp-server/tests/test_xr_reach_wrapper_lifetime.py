"""`uap xr reach` / `--look-at` probes must not leave unreal wrappers behind (editor crash 2026-12-21).

The editor died twice in python311 (EXCEPTION_ACCESS_VIOLATION, no game frames) right after a
successful `uap xr reach` probe. The probe kept every actor / component / struct wrapper as a
module-level name (plus `_FA_CACHE`), so they lived in the exec namespace, a reference cycle once a
helper `def` exists, and were torn down inside the nested `gc.collect()` of the exec wrapper.
Contract now: after the probe script returns, with the cyclic collector OFF, every wrapper it made
is already freed by refcount, and the namespace holds no unreal-typed value."""

from __future__ import annotations

import contextlib
import gc
import io
import json
import sys
import types
import weakref

import pytest

from unreal_agent_player import xr_reach

LIVE: list = []


def _track(obj):
    LIVE.append(weakref.ref(obj))
    return obj


class _W:
    """Fake unreal wrapper; __module__ == 'unreal' like the real ones."""
    __module__ = "unreal"

    def __init__(self):
        _track(self)


class Vector(_W):
    def __init__(self, x=0.0, y=0.0, z=0.0):
        super().__init__()
        self.x, self.y, self.z = x, y, z


class Rotator(_W):
    pitch = yaw = roll = 0.0


class Transform(_W):
    def __init__(self):
        super().__init__()
        self.translation = Vector(1.0, 2.0, 3.0)


class SceneComponent(_W):
    _n = "Comp"

    def get_name(self):
        return self._n

    def get_class(self):
        outer = self

        class _C:
            def get_name(self_inner):
                return type(outer).__name__
        return _C()

    def get_world_transform(self):
        return Transform()

    def get_attach_parent(self):
        return None

    def get_all_socket_names(self):
        return []

    def get_children_components(self, _all):
        return []


class PrimitiveComponent(SceneComponent):
    pass


class CameraComponent(SceneComponent):
    _n = "ReplicatedCamera"


class GripMotionControllerComponent(SceneComponent):
    _n = "Right Grip Motion Controller"
    relative_location = None
    relative_rotation = None

    def __init__(self):
        super().__init__()
        self.relative_location = Vector()
        self.relative_rotation = Rotator()
        self._kids = [GrabSphereComponent()]

    def get_children_components(self, _all):
        return list(self._kids)


class SphereComponent(PrimitiveComponent):
    pass


class GrabSphereComponent(SphereComponent):
    _n = "GrabSphereRight"

    def get_editor_property(self, _n):
        return 4.0


class Actor(_W):
    def __init__(self, name):
        super().__init__()
        self._n = name
        self._comp = PrimitiveComponent()

    def get_name(self):
        return self._n

    def get_fname(self):
        return self._n

    def get_component_by_class(self, _c):
        return self._comp

    def get_components_by_class(self, _c):
        return [self._comp]

    def get_actor_location(self):
        return Vector(10.0, 20.0, 30.0)

    def get_actor_rotation(self):
        return Rotator()


class Pawn(Actor):
    def __init__(self):
        super().__init__("BP_Pawn_C_0")
        self._ctrl = GripMotionControllerComponent()
        self._cam = CameraComponent()

    def get_components_by_class(self, _c):
        return [self._ctrl, self._cam]


def _fake_unreal(actor, pawn):
    u = types.ModuleType("unreal")
    u.Actor, u.SceneComponent, u.PrimitiveComponent = Actor, SceneComponent, PrimitiveComponent
    u.Vector, u.Transform = Vector, Transform
    u.find_object = lambda outer, name: (
        "level" if name == "PersistentLevel" else
        actor if outer == "level" and name.lower() == actor.get_name().lower() else None)
    pc = types.SimpleNamespace(get_controlled_pawn=lambda: pawn)
    u.GameplayStatics = types.SimpleNamespace(
        get_player_controller=lambda w, i: pc, get_all_actors_of_class=lambda w, c: [])
    u.MathLibrary = types.SimpleNamespace(
        inverse_transform_location=lambda tf, v: Vector(v.x, v.y, v.z),
        transform_location=lambda tf, v: Vector(v.x, v.y, v.z),
        find_look_at_rotation=lambda a, b: Rotator())
    u.SystemLibrary = types.SimpleNamespace(get_component_bounds=lambda c: (Vector(),))
    return u


def _run(code):
    actor, pawn = Actor("SOBookItem_1"), Pawn()
    saved = sys.modules.get("unreal")
    sys.modules["unreal"] = _fake_unreal(actor, pawn)
    world = types.SimpleNamespace()   # like the real one: no persistent_level
    ns = {"UAP_WORLD": world, "__name__": "__main__"}
    out = io.StringIO()
    LIVE.clear()
    was = gc.isenabled()
    gc.disable()          # refcount only: the cyclic collector must not be what frees them
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(code, "<probe>", "exec"), ns)  # noqa: S102
        return ns, out.getvalue(), (actor, pawn)
    finally:
        if was:
            gc.enable()
        if saved is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = saved


def _probe_json(text):
    line = [ln for ln in text.splitlines() if ln.startswith(xr_reach.MARK)][-1]
    return json.loads(line[len(xr_reach.MARK):])


def _unreal_names(ns):
    return sorted(k for k, v in ns.items()
                  if type(v).__module__ == "unreal" and not isinstance(v, type) and not callable(v))


@pytest.mark.parametrize("code", [
    xr_reach.reach_code("right", "SOBookItem_1"),
    xr_reach.reach_code("right", "SOBookItem_1.Comp"),
    xr_reach.reach_code("right", "SOBookItem_1", (1.0, 2.0, 3.0)),
    xr_reach.look_code("SOBookItem_1", 170),
], ids=["reach", "reach-component", "reach-offset", "look"])
def test_probe_leaves_no_unreal_wrapper_behind(code):
    ns, text, keep = _run(code)
    res = _probe_json(text)
    assert res["ok"] is True, res
    assert _unreal_names(ns) == [], "module-level wrappers outlive the probe"
    # The fixtures (actor, pawn and their parts) are held by the test; everything the probe MADE
    # (structs, bound temporaries) must be gone with the cyclic collector off.
    alive = [r() for r in LIVE if r() is not None]
    owned = {id(o) for o in _closure(keep)}
    leaked = [o for o in alive if id(o) not in owned]
    assert leaked == [], (
        f"probe leaked {len(leaked)} wrapper(s): {[type(o).__name__ for o in leaked]}")
    # The cache that held actor wrappers across the run is empty.
    assert ns["_FA_CACHE"] == {}


def _closure(roots):
    seen, stack = {}, list(roots)
    while stack:
        o = stack.pop()
        if id(o) in seen or not isinstance(o, _W):
            continue
        seen[id(o)] = o
        stack.extend(v for v in vars(o).values())
        stack.extend(x for v in vars(o).values() if isinstance(v, list) for x in v)
    return seen.values()


def test_probe_results_are_plain_json_values():
    _, text, _ = _run(xr_reach.reach_code("right", "SOBookItem_1"))
    res = _probe_json(text)
    for key in ("target", "grab", "delta_tracking", "ctrl_rel_loc", "ctrl_rel_rot"):
        assert all(isinstance(x, float) for x in res[key]), key
    assert res["grab_component"] == "GrabSphereRight" and res["grab_radius"] == 4.0
