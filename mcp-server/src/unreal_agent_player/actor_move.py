"""Editor-side probe for `uap actor teleport`.

Teleports ANY actor in a PIE world (the server world by default) with K2_TeleportTo, the same
plain gameplay call `uap pawn teleport` uses. NO property is written, so no PostEditChange /
RerunConstructionScripts fires on the PIE actor (the failure the exec PIE-write guard exists for,
CRASH-0BD72FF1). Afterwards a pawn's movement is stopped (movement component velocity, and the
controller's current move / AI path), so an AI does not resume a path from the old floor.
Refuses when the world is not a PIE one. Every move is logged to the UE log (LogTemp).

The script prints one marker line of JSON (xr_reach.MARK); nothing in it may contain the text of a
python file extension (UE's remote exec reads the first one as a script path).
"""

from __future__ import annotations

from unreal_agent_player.xr_reach import _COMMON, _lit

_LOOKUP = r'''

def _class_of(want):
    # Class from the spec (BP_Foo or BP_Foo_C): a native class by attribute, a Blueprint class via
    # the asset registry (plain asset-data structs, no actor wrappers) -> its generated-class path.
    _n = want[:-2] if want.lower().endswith("_c") else want
    _nat = getattr(_u, _n, None)
    if isinstance(_nat, type) and issubclass(_nat, _u.Actor):
        return _nat
    try:
        _reg = _u.AssetRegistryHelpers.get_asset_registry()
        for _ad in _reg.get_all_assets():
            if str(_ad.asset_name).lower() == _n.lower():
                _c = _u.find_object(None, "%s.%s_C" % (_ad.package_name, _ad.asset_name))
                if _c is not None:
                    return _c
    except Exception:
        pass
    return None


def _lookup(spec):
    # Direct lookup, never a whole-actor scan. 1) exact object path, or a bare actor name in the PIE
    # world's persistent level (find_object returns one object). 2) class-filtered scan with the
    # class derived from the name. Only hits are returned; no other wrapper is ever created.
    _lvl = _w.get_outer().get_path_name() + ":PersistentLevel."
    _o = _u.find_object(None, spec if "." in spec else _lvl + spec)
    if _o is not None and isinstance(_o, _u.Actor):
        return [_o]
    _c = _class_of(spec)
    if _c is None:
        return []
    return list(_u.GameplayStatics.get_all_actors_of_class(_w, _c))
'''

_TELEPORT = r'''
def _actor_main(_spec, _dx, _dy, _dz, _yv, _all):
    # EVERY unreal wrapper (actors, vectors, rotators, the world's outer) lives in THIS frame, so
    # refcounting frees them when it returns, before the exec wrapper's gc.collect() runs. At module
    # level they sat in the exec namespace and were torn down inside the nested cyclic collect (the
    # editor crash `uap xr reach` hit in python311, 2026-12-21). Only plain values leave it.
    if "UEDPIE" not in _w.get_outer().get_name():
        return {"ok": False, "error": "refusing: world %s is not a PIE world (start PIE first)" % _w.get_outer().get_name()}
    _hits = _lookup(_spec)
    if not _hits:
        return {"ok": False, "error": "no actor matches %r (name, label or class) in world %s" % (_spec, _w.get_name())}
    if len(_hits) > 1 and not _all:
        return {"ok": False, "error": "actor %r matched %d actors (pass --all to move every one): %s"
                % (_spec, len(_hits), [_h.get_name() for _h in _hits][:8])}
    _res = []
    for _act in _hits:
        _from = _act.get_actor_location()
        _dest = _u.Vector(_from.x if _dx is None else _dx, _from.y if _dy is None else _dy,
                          _from.z if _dz is None else _dz)
        _yaw = _act.get_actor_rotation().yaw if _yv[0] is None else _yv[0]
        _rot = _act.get_actor_rotation()
        _ok = _act.teleport(_dest, _u.Rotator(_rot.roll, _rot.pitch, _yaw))
        _stopped = []
        if _ok:
            try:
                _ctl = _act.get_controller()
            except Exception:
                _ctl = None
            if _ctl is not None:
                try:
                    _ctl.stop_movement()
                    _stopped.append("controller.stop_movement")
                except Exception:
                    pass
            try:
                _mc = _act.get_component_by_class(_u.MovementComponent)
            except Exception:
                _mc = None
            if _mc is not None:
                try:
                    _mc.stop_movement_immediately()
                    _stopped.append("stop_movement_immediately")
                except Exception:
                    pass
        _to = _act.get_actor_location()
        _u.log("uap actor: %s %s -> %s yaw %.1f ok=%s world=%s stopped=%s" % (
            _act.get_name(), _v(_from), _v(_to), _yaw, _ok, _w.get_name(), _stopped))
        _res.append({"actor": _act.get_name(), "class": _cname(_act), "from": _v(_from), "to": _v(_to),
                     "ok": bool(_ok), "stopped": _stopped})
    _bad = [_r["actor"] for _r in _res if not _r["ok"]]
    return {"ok": not _bad, "world": _w.get_name(), "moved": _res, "to": _res[0]["to"], "from": _res[0]["from"],
            "yaw": _yv[0],
            "error": None if not _bad else "K2_TeleportTo returned false (blocked at the destination?): %s" % _bad}


try:
    _emit(_actor_main("__ACTOR__", __X__, __Y__, __Z__, [__YAW__], __ALL__))
finally:
    # Nothing unreal may outlive the probe in the shared remote-exec namespace (stale wrappers
    # crashed the editor on level teardown, 17tm467hj4r).
    _FA_CACHE.clear()
    _FA_WHY.clear()
    _pawn = _pc = _w = None
'''


def _num(v: float | None) -> str:
    return "None" if v is None else repr(float(v))


def teleport_code(actor: str, x: float | None = None, y: float | None = None, z: float | None = None,
                  yaw: float | None = None, move_all: bool = False) -> str:
    # The actor spec is substituted LAST so text inside it is never rewritten.
    return (_COMMON + _LOOKUP + _TELEPORT.replace("__ALL__", repr(bool(move_all)))
            .replace("__X__", _num(x)).replace("__Y__", _num(y)).replace("__Z__", _num(z))
            .replace("__YAW__", _num(yaw)).replace("__ACTOR__", _lit(actor)))
