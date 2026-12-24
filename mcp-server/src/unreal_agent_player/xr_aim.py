"""`uap xr aim --hand H --at TARGET`: the hand pose that puts a hand's laser on a target [17tm467jtn1].

Guessing hand angles does not work: the laser is not the controller's forward. In flat PIE it is the
controller pitched -90, on a headset it is the OpenXR aim pose, and VRExpansion may add a profile
offset. A level laser therefore needs a pose with pitch near +90, where yaw and roll swap roles.

So nothing is assumed. The probe reads where the laser starts and points, in the pawn's tracking
space. With the pose that produced it, that gives the ray IN THE HAND'S OWN FRAME (`calibrate`),
which does not change when the hand turns. `solve` then turns the hand so this ray passes through the
target. After a pose the same two steps on a fresh reading are the correction.

Two parts: pure math and verdict (no unreal, tested directly), and the editor-side probe script
(same rules as xr_reach: wrappers stay in one frame, one marker line of JSON).
"""

from __future__ import annotations

import math

from unreal_agent_player.xr_reach import _COMMON, _lit

# --- math (vectors are [x, y, z] in cm; rotations are UE (pitch, yaw, roll) in degrees) --------


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a, b) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _sub(a, b) -> list[float]:
    return [x - y for x, y in zip(a, b)]


def _norm(a) -> list[float]:
    n = math.sqrt(_dot(a, a))
    if n < 1e-9:
        raise ValueError("zero-length direction")
    return [x / n for x in a]


def length(a) -> float:
    return math.sqrt(_dot(a, a))


def angle_deg(a, b) -> float:
    a, b = _norm(a), _norm(b)
    return math.degrees(math.atan2(length(_cross(a, b)), _dot(a, b)))


def rot_axes(rot) -> list[list[float]]:
    """World X, Y, Z axes of a UE FRotator (FRotationMatrix)."""
    p, y, r = (math.radians(v) for v in rot)
    sp, cp, sy, cy, sr, cr = (math.sin(p), math.cos(p), math.sin(y), math.cos(y),
                              math.sin(r), math.cos(r))
    return [[cp * cy, cp * sy, sp],
            [sr * sp * cy - cr * sy, sr * sp * sy + cr * cy, -sr * cp],
            [-(cr * sp * cy + sr * sy), cy * sr - cr * sp * sy, cr * cp]]


def axes_rot(axes) -> list[float]:
    """The FRotator (pitch, yaw, roll) of three axes; atan2 keeps every angle in -180..180."""
    x, y, z = axes
    pitch = math.atan2(x[2], math.hypot(x[0], x[1]))
    yaw = math.atan2(x[1], x[0])
    side = [-math.sin(yaw), math.cos(yaw), 0.0]
    roll = math.atan2(_dot(z, side), _dot(y, side))
    return [math.degrees(v) for v in (pitch, yaw, roll)]


def _to_hand(axes, v) -> list[float]:
    return [_dot(v, a) for a in axes]


def _from_hand(axes, v) -> list[float]:
    return [sum(axes[i][k] * v[i] for i in range(3)) for k in range(3)]


def calibrate(pos, rot, origin, direction) -> tuple[list[float], list[float]]:
    """The laser in the hand's own frame: (start offset, direction), from a pose and the ray it gave."""
    axes = rot_axes(rot)
    return _to_hand(axes, _sub(origin, pos)), _norm(_to_hand(axes, direction))


def _side(v, ref) -> list[float] | None:
    """`ref` with its part along `v` removed, or None when they are (almost) parallel."""
    s = _sub(ref, [_dot(ref, v) * c for c in v])
    return _norm(s) if length(s) > 0.05 else None


def _turn(d_hand, u_hand, d, up, twist) -> list[list[float]]:
    """Axes of the hand whose own `d_hand` lies along `d` and whose `u_hand` is as upright as it can be."""
    u = _side(d, up) or _side(d, [1.0, 0.0, 0.0]) or _side(d, [0.0, 1.0, 0.0])
    s = _cross(u, d)
    c, n = math.cos(math.radians(twist)), math.sin(math.radians(twist))
    u = [c * a + n * b for a, b in zip(u, s)]
    s = _cross(u, d)
    s_hand = _cross(u_hand, d_hand)
    # Row i = where the hand's axis i ends up.
    return [[d_hand[i] * d[k] + s_hand[i] * s[k] + u_hand[i] * u[k] for k in range(3)]
            for i in range(3)]


def solve(pos, target, offset, d_hand, up) -> dict:
    """Rotation for a hand at `pos` so the ray (`offset`, `d_hand` in the hand frame) meets `target`.

    The laser starts beside the hand's origin, so turning the hand also moves the start: iterate to
    the fixed point. Returns {rot, origin, direction, distance}, all in the space of `pos`."""
    room = length(_sub(target, pos))
    if room <= max(1.0, 1.5 * length(offset)):
        raise ValueError(f"the hand is only {room:.1f} cm from the target: too close to aim. "
                         "Place it further away with --from X,Y,Z (tracking space)")
    # The hand's own "up" while pointing: its X (thumb side of a fist), or its Z if X is the ray.
    u_hand = _side(d_hand, [1.0, 0.0, 0.0]) or _side(d_hand, [0.0, 0.0, 1.0])
    d = _norm(_sub(target, pos))
    # A level laser puts the pitch at exactly 90, where rotators lose precision (VRExpansion snaps
    # there). Two degrees of twist about the ray moves off that point and does not move the ray.
    for twist in (0.0, 2.0):
        for _ in range(60):
            axes = _turn(d_hand, u_hand, d, up, twist)
            origin = [p + o for p, o in zip(pos, _from_hand(axes, offset))]
            nxt = _norm(_sub(target, origin))
            done = length(_sub(nxt, d)) < 1e-10
            d = nxt
            if done:
                break
        rot = axes_rot(axes)
        if abs(rot[0]) < 89.0:
            break
    return {"rot": rot, "origin": origin, "direction": d, "distance": length(_sub(target, origin))}


def ray_miss(origin, direction, point) -> float:
    """How far a ray (not the line behind it) passes from a point, cm."""
    v = _sub(point, origin)
    t = max(0.0, _dot(v, direction))
    return length(_sub(v, [t * c for c in direction]))


# --- verdict -----------------------------------------------------------------------------------

_PINNED_CM = 1.0


def judge(probe: dict, tolerance: float) -> tuple[bool, str]:
    """(on target, why not). Only what the game's own laser / a trace really hit counts."""
    ray, target = probe["ray"], probe["target"]
    dist = length(_sub(target, ray["origin"]))
    if probe["kind"] == "panel":
        laser = probe.get("laser")
        if not laser:
            return False, "this pawn has no laser on that hand (open the menu first: it creates the lasers)"
        if not laser.get("active"):
            return False, "the laser of that hand is switched off (it is on while a menu is open)"
        hit = laser.get("hit")
        if not hit:
            return False, f"the laser hits no panel ({_trace_text(probe)})"
        if ray_miss(ray["origin"], ray["direction"], hit["point"]) > _PINNED_CM:
            return False, ("the laser's hit is not on its own ray: a dev command holds it in place "
                           "(for example `vrmenu.dev.colourbars free left|right` lets go)")
        if not hit.get("is_target"):
            return False, f"the laser hits {hit['actor']}.{hit['component']} instead"
        off = length(_sub(hit["point"], target))
        if off > tolerance:
            return False, f"the laser hits the right panel but {off:.1f} cm from the spot"
        return True, ""
    trace = probe.get("trace")
    if probe["kind"] == "point":
        miss = ray_miss(ray["origin"], ray["direction"], target)
        if miss > tolerance:
            return False, f"the ray passes {miss:.1f} cm from the point"
        if trace and trace["distance"] < dist - tolerance:
            return False, f"something is in front of the point ({_trace_text(probe)})"
        return True, ""
    own = probe.get("own_distance")
    if trace and trace.get("is_target"):
        return True, ""
    # An item may ignore the visibility channel: a trace against the item itself still counts, as
    # long as nothing else is in front of it.
    if own is not None and (trace is None or own <= trace["distance"] + 0.5):
        return True, ""
    if own is not None:
        return False, f"something is in front of the target ({_trace_text(probe)})"
    return False, f"the ray does not hit the target ({_trace_text(probe)})"


def _trace_text(probe: dict) -> str:
    t = probe.get("trace")
    if not t:
        return "the ray hits nothing"
    return f"the ray hits {t['actor']}.{t['component']} at {t['distance']:.0f} cm"


# --- editor-side probe -------------------------------------------------------------------------

_AIM = r'''
def _hit_dict(h, start):
    # HitResult.to_tuple(): 5 = impact point, 9 = actor, 10 = component.
    t = h.to_tuple()
    p = _v(t[5])
    return {"actor": t[9].get_name() if t[9] else None, "component": t[10].get_name() if t[10] else None,
            "point": p, "distance": sum((a - b) ** 2 for a, b in zip(p, start)) ** 0.5}, t[9], t[10]


def _panel_uv(pc, p):
    # Same as UWidgetComponent::GetLocalHitLocation on a flat panel, as fractions.
    l = _u.MathLibrary.inverse_transform_location(pc.get_world_transform(), _u.Vector(p[0], p[1], p[2]))
    d, v = pc.get_current_draw_size(), pc.get_pivot()
    if d.x <= 0 or d.y <= 0:
        return None
    return [v.x - l.y / d.x, v.y - l.z / d.y]


def _panel_point(pc, uv):
    d, v = pc.get_current_draw_size(), pc.get_pivot()
    if d.x <= 0 or d.y <= 0:
        return None
    return _v(_u.MathLibrary.transform_location(
        pc.get_world_transform(), _u.Vector(0.0, (v.x - uv[0]) * d.x, (v.y - uv[1]) * d.y)))


def _is_panel(c):
    return isinstance(c, _u.WidgetComponent)


def _aim_target(_spec, _point, _uv, _off):
    # -> (dict with kind / target / names, or error; the actor; the component)
    if _point is not None:
        return {"kind": "point", "target": list(_point), "target_how": "world point"}, None, None
    an, cn = (_spec.split(".", 1) + [""])[:2]
    act, amb = _find_actor(an)
    if act is None:
        return {"error": _fa_fail(an, amb)}, None, None
    comps = list(act.get_components_by_class(_u.SceneComponent))
    comp = None
    if cn:
        comp = next((c for c in comps if c.get_name().lower() == cn.lower()), None)
        if comp is None:
            return {"error": "actor %s has no component %r; it has: %s"
                    % (act.get_name(), cn, sorted(c.get_name() for c in comps)[:40])}, None, None
        if _uv is not None and not _is_panel(comp):
            return {"error": "%s.%s is a %s, not a widget panel: --uv needs a panel"
                    % (act.get_name(), comp.get_name(), _cname(comp))}, None, None
    else:
        shown = [c for c in comps if isinstance(c, _u.PrimitiveComponent) and c.is_visible()]
        panels = [c for c in shown if _is_panel(c)]
        solid = [c for c in shown if isinstance(c, (_u.StaticMeshComponent, _u.SkeletalMeshComponent))]
        if _uv is not None or (panels and not solid):
            if len(panels) != 1:
                return {"error": "actor %s has %d visible widget panels, name one as Actor.Component: %s"
                        % (act.get_name(), len(panels), [c.get_name() for c in panels])}, None, None
            comp = panels[0]
        elif solid:
            comp = max(solid, key=lambda c: float(_u.SystemLibrary.get_component_bounds(c)[2]))
        elif shown:
            comp = shown[0]
    names = {"actor": act.get_name(), "component": comp.get_name() if comp is not None else None}
    if comp is not None and _is_panel(comp) and _off is None:
        if comp.get_geometry_mode() != _u.WidgetGeometryMode.PLANE:
            return {"error": "%(actor)s.%(component)s is a curved panel; only flat panels are supported" % names}, None, None
        uv = _uv if _uv is not None else (0.5, 0.5)
        tp = _panel_point(comp, uv)
        if tp is None:
            return {"error": "%(actor)s.%(component)s has not been drawn yet (draw size 0)" % names}, None, None
        names.update({"kind": "panel", "target": tp, "target_how": "panel spot", "uv": list(uv),
                      "panel_visible": bool(comp.is_visible())})
        return names, act, comp
    if _off is not None:
        tf = comp.get_world_transform() if comp is not None else act.get_actor_transform()
        tp = _v(_u.MathLibrary.transform_location(tf, _u.Vector(_off[0], _off[1], _off[2])))
        how = "component local offset"
    elif comp is not None and isinstance(comp, _u.PrimitiveComponent):
        tp, how = _v(_u.SystemLibrary.get_component_bounds(comp)[0]), "component bounds centre"
    elif comp is not None:
        tp, how = _v(comp.get_world_transform().translation), "component location"
    else:
        tp, how = _v(act.get_actor_location()), "actor location"
    names.update({"kind": "object", "target": tp, "target_how": how,
                  # A part without a shape cannot be hit itself; its actor can.
                  "whole_actor": not cn or not isinstance(comp, _u.PrimitiveComponent)})
    return names, act, comp


def _aim_laser(_hand):
    # The hand's widget laser, an active one first. It may hang on the hand's Aim controller instead
    # of the grip one: both follow the injected pose, and the ray is measured, so either is fine.
    best, rank = None, None
    for c in _pawn.get_components_by_class(_u.WidgetInteractionComponent):
        par, on_hand = c.get_attach_parent(), _hand in c.get_name().lower()
        while par is not None and not on_hand:
            on_hand = _cname(par).endswith("MotionControllerComponent") and _hand in par.get_name().lower()
            par = par.get_attach_parent()
        if on_hand and (best is None or bool(c.is_active()) > rank):
            best, rank = c, bool(c.is_active())
    return best


def _aim_ray(_hand, _ctrl, _laser):
    if _laser is not None:
        tf = _laser.get_world_transform()
        return _v(tf.translation), _v(_laser.get_forward_vector()), "laser " + _laser.get_name()
    cls = getattr(_u, "VRLaserPointerComponent", None)
    if cls is not None:
        r = cls.get_aim_ray_for_controller(_ctrl, _hand.capitalize())
        if r:
            return _v(r[0]), _v(r[1]), "GetAimRayForController (the ray of the laser and the distance grab)"
    tf = _ctrl.get_world_transform()
    return _v(tf.translation), _v(_ctrl.get_forward_vector()), "controller forward (no laser on this pawn)"


def _aim_rest(_hand, _tp):
    # Where a player would hold the hand to point at the target: ahead of the head, to its side.
    cam = None
    for c in _pawn.get_components_by_class(_u.CameraComponent):
        if cam is None or "replicated" in c.get_name().lower():
            cam = c
    if cam is None:
        return None
    e = _v(cam.get_world_transform().translation)
    f = [_tp[0] - e[0], _tp[1] - e[1]]
    n = (f[0] ** 2 + f[1] ** 2) ** 0.5
    if n < 1.0:
        w = cam.get_forward_vector()
        f, n = [w.x, w.y], max(1e-6, (w.x ** 2 + w.y ** 2) ** 0.5)
    f = [f[0] / n, f[1] / n]
    s = -18.0 if _hand == "left" else 18.0
    return [e[0] + 25.0 * f[0] - s * f[1], e[1] + 25.0 * f[1] + s * f[0], e[2] - 25.0]


def _aim_main(_hand, _spec, _point, _uv, _off):
    # Every unreal wrapper lives in this frame or a helper's, never at module level (see _reach_main).
    if _pawn is None:
        return {"ok": False, "error": "client has no controlled pawn (no PIE, or the VR pawn is not possessed)"}
    ctrl, seen = None, []
    for c in _pawn.get_components_by_class(_u.SceneComponent):
        n = c.get_name().lower()
        if _cname(c).endswith("MotionControllerComponent"):
            seen.append(c.get_name())
            if _hand in n and "aim" not in n and ctrl is None:
                ctrl = c
    if ctrl is None:
        return {"ok": False, "error": "no %s motion controller on pawn %s (found %s): aiming needs the VR pawn" % (_hand, _pawn.get_name(), seen)}
    res, act, comp = _aim_target(_spec, _point, _uv, _off)
    if "error" in res:
        return {"ok": False, "error": res["error"]}
    ml, tp = _u.MathLibrary, res["target"]
    laser = _aim_laser(_hand)
    org, fwd, src = _aim_ray(_hand, ctrl, laser)
    par = ctrl.get_attach_parent()
    ptf = par.get_world_transform() if par is not None else _u.Transform()

    def loc_t(p):
        return _v(ml.inverse_transform_location(ptf, _u.Vector(p[0], p[1], p[2])))

    def dir_t(d):
        return _v(ml.inverse_transform_direction(ptf, _u.Vector(d[0], d[1], d[2])))

    rest = _aim_rest(_hand, tp)
    rr = ctrl.relative_rotation
    try:
        frame = int(_u.SystemLibrary.get_frame_count())
    except Exception:
        frame = None
    res.update({"ok": True, "frame": frame, "controller": ctrl.get_name(),
                "ray": {"origin": org, "direction": fwd, "source": src},
                "origin_t": loc_t(org), "direction_t": dir_t(fwd), "target_t": loc_t(tp),
                "up_t": dir_t([0.0, 0.0, 1.0]), "rest_t": loc_t(rest) if rest else None,
                "ctrl_loc_t": _v(ctrl.relative_location),
                "ctrl_rot_t": [float(rr.pitch), float(rr.yaw), float(rr.roll)]})
    res["laser"] = None
    if laser is not None:
        ld = {"name": laser.get_name(), "active": bool(laser.is_active()),
              "range_cm": float(laser.interaction_distance), "hit": None}
        hd, _ha, hc = _hit_dict(laser.get_last_hit_result(), org)
        if hc is not None:
            hd["is_target"] = comp is not None and hc == comp
            if _is_panel(hc):
                hd["uv"] = _panel_uv(hc, hd["point"])
            ld["hit"] = hd
        res["laser"] = ld
    far = sum((a - b) ** 2 for a, b in zip(tp, org)) ** 0.5 + 500.0
    a = _u.Vector(org[0], org[1], org[2])
    b = _u.Vector(org[0] + far * fwd[0], org[1] + far * fwd[1], org[2] + far * fwd[2])
    # Visibility. UE 5.8 names it ECC_VISIBILITY and warns on every use of the old name.
    vis = getattr(_u.TraceTypeQuery, "ECC_VISIBILITY", None)
    if vis is None:
        vis = _u.TraceTypeQuery.TRACE_TYPE_QUERY1
    h = _u.SystemLibrary.line_trace_single(_w, a, b, vis, False, [_pawn], _u.DrawDebugTrace.NONE, True)
    res["trace"] = None
    if h is not None:
        td, ta, tc = _hit_dict(h, org)
        td["is_target"] = (act is not None and ta == act and (res.get("whole_actor", False) or tc == comp))
        res["trace"] = td
    res["own_distance"] = None
    if res["kind"] == "object" and comp is not None and isinstance(comp, _u.PrimitiveComponent):
        r = comp.line_trace_component(a, b, False, False, False)
        if r:
            res["own_distance"] = sum((x - y) ** 2 for x, y in zip(_v(r[0]), org)) ** 0.5
    return res


try:
    _emit(_aim_main("__HAND__", "__TARGET__", __POINT__, __UV__, __OFFSET__))
finally:
    _FA_CACHE.clear()
    _FA_WHY.clear()
    _pawn = _pc = _w = None
'''


def _tuple_lit(v) -> str:
    return "None" if v is None else repr(tuple(float(x) for x in v))


def aim_code(hand: str, target: str = "", point=None, uv=None, offset=None) -> str:
    """The probe. Give either `target` (Actor[.Component]) or `point` (world cm)."""
    # The target name goes in LAST, so text inside it is never rewritten.
    return _COMMON + (_AIM.replace("__HAND__", _lit(hand.lower())).replace("__POINT__", _tuple_lit(point))
                      .replace("__UV__", _tuple_lit(uv)).replace("__OFFSET__", _tuple_lit(offset))
                      .replace("__TARGET__", _lit(target)))
