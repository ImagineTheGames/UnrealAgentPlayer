"""Does an injected hand pose actually reach a hand on the pawn? [17tm466gfx4]

InjectXRControllerPose only STORES the pose on the fake controller and returns True. A pawn that
never reads the controller (a flat desktop pawn whose hands are parented to the camera, with VRE's
`bUseWithoutTracking` set or the component not ticking) answers True and does not move. This probe
reads, in the client's PIE world, whether that hand's motion controller component polls at all.
It is a read of component state, not of a position after a delay, so it needs no settle time.
"""

from __future__ import annotations

import json

MARK = "@@UAP_XR_PROBE@@"      # same marker as xr_reach, so xr_reach.parse_probe reads it

_PROBE = r'''
import json as _j
import unreal as _u

_HAND = __HAND__
_ALL = __ALL__


def _worlds():
    w = globals().get("UAP_WORLD")
    if not _ALL:
        return [w] if w else []
    out = []
    for o in _u.ObjectIterator(_u.World):
        if o.get_name() and "UEDPIE_" in o.get_path_name() and _u.GameplayStatics.get_player_controller(o, 0):
            out.append(o)
    return out


def _source(c):
    return str(c.get_editor_property("motion_source")).lower()


def _why_not(c):
    """None when the component reads the controller, else the reason it does not."""
    try:
        if c.get_editor_property("use_without_tracking"):
            return "bUseWithoutTracking is set (the hand is placed by the game, the controller is never read)"
    except Exception:
        pass                      # not a VRExpansion controller: it has no such switch
    if not c.is_active():
        return "the component is not active"
    if not c.is_component_tick_enabled():
        return "the component does not tick"
    return None


def _check(world):
    pc = _u.GameplayStatics.get_player_controller(world, 0)
    pawn = pc.get_controlled_pawn() if pc else None
    if not pawn:
        return {"delivered": False, "pawn": None, "reason": "no pawn yet in this PIE world"}
    d = {"pawn": pawn.get_class().get_name(), "delivered": False}
    if not pawn.is_locally_controlled():
        d["reason"] = "the pawn is not locally controlled, so its hands do not poll a controller"
        return d
    names = [_HAND, _HAND + "hand", _HAND + "grip", _HAND + "aim"]
    hands = [c for c in pawn.get_components_by_class(_u.MotionControllerComponent) if _source(c) in names]
    if not hands:
        d["reason"] = "the pawn has no motion controller component for the %s hand" % _HAND
        return d
    why = []
    for c in hands:
        reason = _why_not(c)
        if reason is None:
            d["delivered"] = True
            d["component"] = c.get_name()
            return d
        why.append("%s: %s" % (c.get_name(), reason))
    d["reason"] = "; ".join(why)
    return d


_res = [_check(w) for w in _worlds()]
if not _res:
    _res = [{"delivered": False, "pawn": None, "reason": "no PIE world"}]
_bad = [r for r in _res if not r["delivered"]]
_out = dict(_bad[0] if _bad else _res[0])
_out["ok"] = True
if _ALL:
    _out["clients"] = _res
print("@@UAP_XR_PROBE@@" + _j.dumps(_out))
'''


def delivery_code(hand: str, all_clients: bool = False) -> str:
    """Editor Python that reports whether `hand` ('left'/'right') of the pawn reads the controller."""
    return (_PROBE.replace("__HAND__", json.dumps(hand.lower()))
            .replace("__ALL__", "True" if all_clients else "False"))


def verdict(probe: dict, pose_tracked: bool = True) -> dict:
    """Turn a probe result into the fields the CLI/MCP answer carries.

    `delivered` is True/False when the pawn was read, None when it could not be (no editor Python)."""
    if not probe.get("ok"):
        return {"delivered": None,
                "delivery_note": "could not check whether the pawn reads this pose: "
                                 + str(probe.get("error", "probe failed"))[:300]}
    out: dict = {"delivered": bool(probe.get("delivered"))}
    if probe.get("pawn"):
        out["pawn"] = probe["pawn"]
    if probe.get("clients"):
        out["delivery_clients"] = probe["clients"]
    if not out["delivered"]:
        out["delivery_note"] = str(probe.get("reason") or "the pawn does not read the controller")
    return out

