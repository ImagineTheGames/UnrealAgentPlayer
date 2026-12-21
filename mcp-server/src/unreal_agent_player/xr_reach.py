"""Editor-side probes for `uap xr reach` and `uap screenshot --look-at`.

Both verbs need the live pawn's geometry (where the item is, where the hand's grab sphere is, how
the tracking space is placed in the world). That is a READ, so it runs as `uap exec` Python in the
client's PIE world (UAP_WORLD); the pose itself goes out through the normal `xr pose` RC call.

`xr pose` is TRACKING-space and the hand mesh / grab sphere sit at an offset from the controller
(plus a measured, unexplained +8 cm on x in flat PIE), so guessing the pose misses small items. The
verb is therefore CLOSED LOOP: pose, read the grab sphere back, move the pose by the remaining error.

The scripts print one marker line holding JSON; nothing in them may contain the text of a python
file extension (UE's remote exec reads the first one as a script path).
"""

from __future__ import annotations

import json

MARK = "@@UAP_XR_PROBE@@"

_COMMON = r'''
import json as _j
import unreal as _u

_w = UAP_WORLD
_pc = _u.GameplayStatics.get_player_controller(_w, 0)
_pawn = _pc.get_controlled_pawn() if _pc else None


def _emit(d):
    print("@@UAP_XR_PROBE@@" + _j.dumps(d))


def _v(x):
    return [x.x, x.y, x.z]


def _cname(c):
    return c.get_class().get_name()


_FA_CACHE = {}


def _fa_actor_class(spec):
    # BP_Lighter_C_0 -> BP_Lighter_C ; StaticMeshActor_12 -> StaticMeshActor (native classes only).
    import re as _re
    m = _re.match(r"^(.*?)_\d+$", spec)
    cls = getattr(_u, m.group(1), None) if m else None
    return cls if isinstance(cls, type) and issubclass(cls, _u.Actor) else None


def _fa_direct(spec):
    # Exact object name in the world's persistent level: one lookup, no actor enumeration.
    for getter in (lambda: _w.persistent_level, lambda: _w.get_level(0)):
        try:
            lvl = getter()
            obj = _u.find_object(lvl, spec) if lvl is not None else None
        except Exception:
            continue
        if obj is not None and isinstance(obj, _u.Actor) and obj.get_name().lower() == spec.lower():
            return obj
    return None


def _fa_scan(spec, want):
    # Class-filtered lookup ONLY (no whole-Actor scan: it crashed python on stale component refs).
    # Returns (hits, why); why names the class tried when nothing matched.
    exact, part, pool = [], [], None
    try:
        cls = _fa_actor_class(spec)
        if cls is None:
            return [], "actor %r not found: no exact object in the persistent level and no native class filter derivable from the name (class tried: none); whole-actor scan is disabled, pass the exact actor name" % spec
        pool = _u.GameplayStatics.get_all_actors_of_class(_w, cls)
        for a in pool:
            n = str(a.get_fname()).lower()
            if n == want:
                exact.append(a)
            elif want in n:
                part.append(a)
        hits = exact or part
        if not hits:
            return [], "actor %r not found by exact name or by class filter %s; whole-actor scan is disabled" % (spec, cls.__name__)
        return [(h, h.get_name()) for h in hits], ""
    finally:
        del pool


_FA_WHY = {}


def _fa_fail(spec, amb):
    return _FA_WHY.get(spec.lower()) or "actor %r matched %d actors: %s" % (spec, len(amb), amb)


def _find_actor(spec):
    want = spec.lower()
    if want in _FA_CACHE:
        return _FA_CACHE[want]
    direct = _fa_direct(spec)
    if direct is not None:
        res = (direct, [])
    else:
        hits, why = _fa_scan(spec, want)
        res = (hits[0][0], []) if len(hits) == 1 else (None, [n for _h, n in hits][:8])
        if why:
            _FA_WHY[want] = why
        del hits
    _FA_CACHE[want] = res
    return res
'''

_REACH = r'''
def _reach_main(_hand, _spec, _off):
    # EVERY unreal wrapper (actor, component, struct) lives in THIS frame, so refcounting frees them
    # all the moment it returns, on the game thread, before the exec wrapper's gc.collect() runs.
    # At module level they used to sit in the exec namespace, a reference cycle once any helper def
    # existed, and were torn down inside the nested cyclic collect: two editor crashes in
    # python311 (EXCEPTION_ACCESS_VIOLATION, no game frames, 2026-12-21). Only plain
    # floats / strings leave this function.
    if _pawn is None:
        return {"ok": False, "error": "client has no controlled pawn (no PIE, or the VR pawn is not possessed)"}
    _an, _cn = (_spec.split(".", 1) + [""])[:2]
    _act, _amb = _find_actor(_an)
    if _act is None:
        return {"ok": False, "error": _fa_fail(_an, _amb)}
    _tp = None
    _how = "actor location"
    _comp = None
    if _cn:
        for _c in _act.get_components_by_class(_u.SceneComponent):
            if _c.get_name().lower() == _cn.lower():
                _comp = _c
                break
        if _comp is None:
            return {"ok": False, "error": "actor %s has no component %r" % (_act.get_name(), _cn)}
    else:
        _comp = _act.get_component_by_class(_u.PrimitiveComponent)
    if _comp is not None:
        try:
            for _s in _comp.get_all_socket_names():
                if any(k in str(_s).lower() for k in ("grip", "hand", "grab")):
                    _tp = _v(_comp.get_socket_location(_s))
                    _how = "socket " + str(_s)
                    break
        except Exception:
            pass
    if _tp is None and _cn and _comp is not None:
        _tp = _v(_u.SystemLibrary.get_component_bounds(_comp)[0])
        _how = "component bounds centre"
    if _off is not None:
        _btf = _comp.get_world_transform() if _comp is not None else _act.get_actor_transform()
        _tp = _v(_u.MathLibrary.transform_location(_btf, _u.Vector(_off[0], _off[1], _off[2])))
        _how = "component local offset %s" % (_off,)
    if _tp is None:
        _tp = _v(_act.get_actor_location())
    _actor_name = _act.get_name()
    _ctrl = None
    _names = []
    for _c in _pawn.get_components_by_class(_u.SceneComponent):
        if _cname(_c) == "GripMotionControllerComponent":
            _names.append(_c.get_name())
            if _hand in _c.get_name().lower() and "aim" not in _c.get_name().lower():
                _ctrl = _c
    if _ctrl is None:
        return {"ok": False, "error": "no %s GripMotionControllerComponent on pawn %s (found %s)" % (_hand, _pawn.get_name(), _names)}
    _grab, _rad, _gname = _ctrl, 0.0, _ctrl.get_name()
    for _c in _ctrl.get_children_components(True):
        if "SphereComponent" in _cname(_c) and "grab" in _c.get_name().lower():
            _grab, _gname = _c, _c.get_name()
            try:
                _rad = float(_c.get_editor_property("sphere_radius"))
            except Exception:
                pass
            break
    _par = _ctrl.get_attach_parent()
    _ptf = _par.get_world_transform() if _par else _u.Transform()
    _gp = _v(_grab.get_world_transform().translation)
    _t1 = _v(_u.MathLibrary.inverse_transform_location(_ptf, _u.Vector(_tp[0], _tp[1], _tp[2])))
    _g1 = _v(_u.MathLibrary.inverse_transform_location(_ptf, _u.Vector(_gp[0], _gp[1], _gp[2])))
    _rl = _v(_ctrl.relative_location)
    _rr = _ctrl.relative_rotation
    _rot = [float(_rr.pitch), float(_rr.yaw), float(_rr.roll)]
    return {"ok": True, "actor": _actor_name, "target_how": _how, "target": _tp,
            "grab": _gp, "grab_component": _gname, "grab_radius": _rad,
            "controller": str(_ctrl.get_name()),
            "delta_tracking": [_t1[0] - _g1[0], _t1[1] - _g1[1], _t1[2] - _g1[2]],
            "ctrl_rel_loc": _rl, "ctrl_rel_rot": _rot}


_hand = "__HAND__"
_spec = "__TARGET__"
_off = __OFFSET__
_emit(_reach_main(_hand, _spec, _off))
_FA_CACHE.clear()
_FA_WHY.clear()
_pawn = _pc = _w = None
'''

_LOOK = r'''
def _look_main(_spec, _eye):
    # Same rule as _reach_main: wrappers stay in this frame, only plain values leave it.
    if _pawn is None:
        return {"ok": False, "error": "client has no controlled pawn (no PIE, or the VR pawn is not possessed)"}
    _cam = None
    for _c in _pawn.get_components_by_class(_u.SceneComponent):
        if "camera" in _cname(_c).lower() and "replicated" in _c.get_name().lower():
            _cam = _c
    if _cam is None:
        for _c in _pawn.get_components_by_class(_u.SceneComponent):
            if "camera" in _cname(_c).lower():
                _cam = _c
    _prot_yaw = float(_pawn.get_actor_rotation().yaw)
    if not _spec:
        return {"ok": True, "pitch": 0.0, "yaw": 0.0, "target": None}
    _spec, _cn = (_spec.split(".", 1) + [""])[:2]
    _act, _amb = _find_actor(_spec)
    if _act is None:
        return {"ok": False, "error": _fa_fail(_spec, _amb)}
    _tp = _v(_act.get_actor_location())
    if _cn:
        for _c in _act.get_components_by_class(_u.SceneComponent):
            if _c.get_name().lower() == _cn.lower():
                _tp = _v(_c.get_world_transform().translation)
    _eyew = _cam.get_world_transform().translation
    _lr = _u.MathLibrary.find_look_at_rotation(_eyew, _u.Vector(_tp[0], _tp[1], _tp[2]))
    _yaw = (float(_lr.yaw) - _prot_yaw + 180.0) % 360.0 - 180.0
    return {"ok": True, "pitch": float(_lr.pitch), "yaw": _yaw, "target": _tp, "actor": _act.get_name()}


_spec = "__TARGET__"
_eye = __EYE__
_emit(_look_main(_spec, _eye))
_FA_CACHE.clear()
_FA_WHY.clear()
_pawn = _pc = _w = None
'''


def _lit(s: str) -> str:
    # The value lands inside a double-quoted literal in the script.
    return json.dumps(str(s))[1:-1]


def reach_code(hand: str, target: str, offset: tuple[float, float, float] | None = None) -> str:
    """`offset` (cm) is in the target component's LOCAL space (actor root when no component is
    named); it replaces the socket / bounds-centre point so a handle off the origin can be reached."""
    off = "None" if offset is None else repr(tuple(float(v) for v in offset))
    return (_COMMON + _REACH.replace("__HAND__", _lit(hand.lower())).replace("__TARGET__", _lit(target))
            .replace("__OFFSET__", off))


def look_code(target: str, eye: float) -> str:
    return _COMMON + _LOOK.replace("__TARGET__", _lit(target)).replace("__EYE__", repr(float(eye)))


def parse_probe(lines: list[str]) -> dict:
    """The JSON the probe printed (last marker wins), or an `ok:false` saying it printed none."""
    found = None
    for line in lines:
        for part in str(line).splitlines():
            if MARK in part:
                try:
                    found = json.loads(part.split(MARK, 1)[1])
                except ValueError:
                    pass
    return found or {"ok": False, "error": "the editor-side probe printed nothing (no PIE, or the "
                                           "script failed): " + " | ".join(str(x) for x in lines)[:300]}
