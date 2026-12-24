"""`uap xr aim --hand H --at TARGET` [17tm467jtn1] and Blueprint actors by name [17tm467jt50].

The probe script really runs here, against a small fake `unreal` with real transforms: a pawn whose
tracking space is moved, turned and tilted, a controller with a profile offset the caller cannot
see, a laser that is NOT the controller's forward, a widget panel and a mesh. So a wrong formula
misses here for the same reason it would in the game."""

from __future__ import annotations

import contextlib
import gc
import io
import json
import math
import random
import sys
import types
import weakref

import pytest

from unreal_agent_player import cli, xr_aim, xr_reach

LIVE: list = []


# --- a tiny unreal with transforms -------------------------------------------------------------

class _W:
    __module__ = "unreal"

    def __init__(self):
        LIVE.append(weakref.ref(self))


class Vector(_W):
    def __init__(self, x=0.0, y=0.0, z=0.0):
        super().__init__()
        self.x, self.y, self.z = float(x), float(y), float(z)


class Rotator(_W):
    def __init__(self, rot):
        super().__init__()
        self.pitch, self.yaw, self.roll = rot


class Transform(_W):
    """Rows of `axes` are the X, Y, Z axes; `loc` the origin."""

    def __init__(self, loc=(0, 0, 0), rot=(0, 0, 0), axes=None):
        super().__init__()
        self.loc, self.axes = list(loc), axes or xr_aim.rot_axes(rot)

    @property
    def translation(self):
        return Vector(*self.loc)

    def turn(self, v):
        return [sum(v[i] * self.axes[i][k] for i in range(3)) for k in range(3)]

    def point(self, p):
        return [a + b for a, b in zip(self.loc, self.turn(p))]

    def inv_turn(self, v):
        return [sum(a * b for a, b in zip(v, ax)) for ax in self.axes]

    def inv_point(self, p):
        return self.inv_turn([a - b for a, b in zip(p, self.loc)])

    def child(self, rel):
        return Transform(self.point(rel.loc), axes=[self.turn(a) for a in rel.axes])


def _l(v):
    return [v.x, v.y, v.z]


class SceneComponent(_W):
    def __init__(self, name, rel=None, parent=None, visible=True):
        super().__init__()
        self._n, self.rel, self._parent, self._vis = name, rel or Transform(), parent, visible

    def get_name(self):
        return self._n

    def get_class(self):
        n = type(self).__name__
        return types.SimpleNamespace(get_name=lambda: n)

    def get_attach_parent(self):
        return self._parent

    def world(self):
        return self._parent.world().child(self.rel) if self._parent else self.rel

    def get_world_transform(self):
        return self.world()

    def get_forward_vector(self):
        return Vector(*self.world().axes[0])

    def is_visible(self):
        return self._vis

    @property
    def relative_location(self):
        return Vector(*self.rel.loc)

    @property
    def relative_rotation(self):
        return Rotator(xr_aim.axes_rot(self.rel.axes))


class PrimitiveComponent(SceneComponent):
    radius = 5.0
    blocks = True          # blocks the visibility channel

    def ray(self, a, d):
        """Distance along a unit ray to a sphere of `radius`, or None."""
        c = [x - y for x, y in zip(self.world().loc, a)]
        t = sum(x * y for x, y in zip(c, d))
        off = math.sqrt(max(0.0, sum(x * x for x in c) - t * t))
        return t - math.sqrt(self.radius ** 2 - off ** 2) if t > 0 and off <= self.radius else None

    def line_trace_component(self, a, b, _cx, _show, _keep):
        a, d, far = _seg(a, b)
        t = self.ray(a, d)
        return (Vector(*[p + t * q for p, q in zip(a, d)]), None, "", None) if t is not None and t <= far else None


class StaticMeshComponent(PrimitiveComponent):
    pass


class SkeletalMeshComponent(PrimitiveComponent):
    pass


class WidgetComponent(PrimitiveComponent):
    size, pivot, scale = (1400.0, 960.0), (0.5, 0.5), 0.1

    def get_current_draw_size(self):
        return Vector(*self.size)

    def get_pivot(self):
        return Vector(*self.pivot)

    def get_geometry_mode(self):
        return "PLANE"

    def world(self):      # a menu panel is scaled down: rows carry the scale
        w = super().world()
        return Transform(w.loc, axes=[[c * self.scale for c in a] for a in w.axes])

    def spot(self, uv):
        return self.world().point([0.0, (self.pivot[0] - uv[0]) * self.size[0],
                                   (self.pivot[1] - uv[1]) * self.size[1]])

    def ray(self, a, d):
        w = self.world()
        n = [c / self.scale for c in w.axes[0]]
        dn = sum(x * y for x, y in zip(d, n))
        if abs(dn) < 1e-6:
            return None
        t = sum((x - y) * z for x, y, z in zip(w.loc, a, n)) / dn
        p = [x - y for x, y in zip([q + t * r for q, r in zip(a, d)], w.loc)]
        loc = [sum(x * y for x, y in zip(p, ax)) / self.scale ** 2 for ax in w.axes]
        inside = abs(loc[1]) <= self.size[0] / 2 and abs(loc[2]) <= self.size[1] / 2
        return t if t > 0 and inside else None


class CameraComponent(SceneComponent):
    pass


class GripMotionControllerComponent(SceneComponent):
    pass


class HitResult(_W):
    def __init__(self, point=(0, 0, 0), actor=None, comp=None):
        super().__init__()
        self._t = (comp is not None, False, 0.0, 0.0, Vector(*point), Vector(*point), None, None, None, actor, comp)

    def to_tuple(self):
        return self._t


class WidgetInteractionComponent(SceneComponent):
    active, interaction_distance, pinned = True, 250.0, None

    def is_active(self):
        return self.active

    def get_last_hit_result(self):
        if self.pinned:
            return self.pinned
        w = self.world()
        best = _nearest(w.loc, w.axes[0], self.interaction_distance)
        # The menu laser goes through walls: only panels count.
        return HitResult(*best[1:]) if best and isinstance(best[3], WidgetComponent) else HitResult()


class Actor(_W):
    def __init__(self, name, comps=()):
        super().__init__()
        self._n, self.comps = name, list(comps)

    def get_name(self):
        return self._n

    get_fname = get_name

    def get_components_by_class(self, cls):
        return [c for c in self.comps if isinstance(c, cls)]

    def get_actor_location(self):
        return Vector(*self.comps[0].world().loc)


def _seg(a, b):
    a, b = _l(a), _l(b)
    v = [y - x for x, y in zip(a, b)]
    n = math.sqrt(sum(x * x for x in v))
    return a, [x / n for x in v], n


SCENE: list = []


def _nearest(a, d, far):
    best = None
    for act in SCENE:
        for c in act.comps:
            if isinstance(c, PrimitiveComponent) and c.blocks:
                t = c.ray(a, d)
                if t is not None and t <= far and (best is None or t < best[0]):
                    best = (t, [p + t * q for p, q in zip(a, d)], act, c)
    return best


def _inv_t(tf, v):
    # Works for the scaled panel too: rows are orthogonal, so divide by their squared length.
    p = [a - b for a, b in zip(_l(v), tf.loc)]
    return Vector(*[sum(a * b for a, b in zip(p, ax)) / sum(c * c for c in ax) for ax in tf.axes])


class Rig:
    """The game: what the probe reads and what InjectXRControllerPose moves."""

    def __init__(self, hand="right", profile=None, ray_rot=(-90.0, 0.0, 0.0), ray_loc=(0, 0, 0),
                 space_rot=(8.0, 130.0, -5.0)):
        space = SceneComponent("VRRoot", Transform((900.0, -400.0, 60.0), space_rot))
        self.profile = profile or Transform()
        self.space, self.frame, self.poses, self.injected = space, 100, [], None
        self.follows, self.lasers = True, {}
        side = hand.capitalize()
        self.hand = hand
        self.ctrl = GripMotionControllerComponent(f"{side} Grip Motion Controller",
                                                  Transform().child(self.profile), space)
        other = "Left" if side == "Right" else "Right"
        off_hand = GripMotionControllerComponent(f"{other} Grip Motion Controller", Transform(), space)
        self.laser = WidgetInteractionComponent(f"VRMenuInteraction_{side}", Transform(ray_loc, ray_rot), self.ctrl)
        wrong = WidgetInteractionComponent(f"VRMenuInteraction_{other}", Transform((0, 0, 0), (-90, 0, 0)), off_hand)
        cam = CameraComponent("ReplicatedCamera", Transform((0, 0, 165)), space)
        self.pawn = Actor("BP_SO_VRcharacter_C_0", [space, off_hand, wrong, self.ctrl, self.laser, cam])
        # A menu panel 120 cm ahead of the head, facing it, and a lighter on a shelf beside it.
        at = space.world().point([120.0, 10.0, 150.0])
        self.panel = WidgetComponent("MenuPanelWidget", Transform(at, (0.0, 130.0 + 180.0 - 12.0, 0.0)))
        self.kiosk = Actor("VRMenuKioskActor_0", [self.panel])
        at = space.world().point([90.0, 130.0, 120.0])
        self.mesh = StaticMeshComponent("Lighter", Transform(at))
        self.item = Actor("BP_Lighter_C_0", [self.mesh, SceneComponent("Flame", Transform(at))])
        SCENE[:] = [self.kiosk, self.item]
        self.streamed: list = []
        self.calls: list = []

    def inject(self, params):
        p, r = params["Position"], params["Orientation"]
        pose = ([p["X"], p["Y"], p["Z"]], [r["Pitch"], r["Yaw"], r["Roll"]])
        self.poses.append(pose)
        self.injected = pose
        if self.follows:
            self.ctrl.rel = Transform(*pose).child(self.profile)
        return True

    def unreal(self):
        u = types.ModuleType("unreal")
        for c in (Actor, SceneComponent, PrimitiveComponent, StaticMeshComponent, SkeletalMeshComponent, Vector,
                  Transform, WidgetComponent, WidgetInteractionComponent, CameraComponent):
            setattr(u, c.__name__, c)
        level, sub = object(), object()

        def find_object(outer, name, *_a):
            self.calls.append(name)
            if outer is WORLD:
                return level if name == "PersistentLevel" else None
            pool = SCENE if outer is level else self.streamed if outer is sub else []
            return next((a for a in pool if a.get_name().lower() == name.lower()), None)

        u.find_object = find_object
        u.EditorLevelUtils = types.SimpleNamespace(get_levels=lambda w: [level, sub])
        u.GameplayStatics = types.SimpleNamespace(
            get_player_controller=lambda w, i: types.SimpleNamespace(get_controlled_pawn=lambda: self.pawn),
            get_all_actors_of_class=lambda w, c: self.of_class(c))
        u.VRMenuKioskActor = type("VRMenuKioskActor", (Actor,), {})
        u.WidgetGeometryMode = types.SimpleNamespace(PLANE="PLANE", CYLINDER="CYLINDER")
        u.TraceTypeQuery = types.SimpleNamespace(TRACE_TYPE_QUERY1=1)
        u.DrawDebugTrace = types.SimpleNamespace(NONE=0)
        u.MathLibrary = types.SimpleNamespace(
            transform_location=lambda tf, v: Vector(*tf.point(_l(v))), inverse_transform_location=_inv_t,
            inverse_transform_direction=lambda tf, v: Vector(*tf.inv_turn(_l(v))))

        def trace(w, a, b, _ch, _cx, _ignore, _dbg, _self):
            a, d, far = _seg(a, b)
            hit = _nearest(a, d, far)
            return HitResult(*hit[1:]) if hit else None

        def frames():
            self.frame += 1
            return self.frame

        u.SystemLibrary = types.SimpleNamespace(
            line_trace_single=trace, get_frame_count=frames,
            get_component_bounds=lambda c: (Vector(*c.world().loc), Vector(), getattr(c, "radius", 0.0)))
        return u

    def of_class(self, cls):
        return [self.kiosk] if cls.__name__ == "VRMenuKioskActor" else []

    def run(self, code):
        saved = sys.modules.get("unreal")
        sys.modules["unreal"] = self.unreal()
        ns, out = {"UAP_WORLD": WORLD, "__name__": "__main__"}, io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(code, "<probe>", "exec"), ns)  # noqa: S102
        finally:
            if saved is None:
                del sys.modules["unreal"]
            else:
                sys.modules["unreal"] = saved
        self.ns = ns
        return xr_reach.parse_probe(out.getvalue().splitlines())


class _World:
    """No `persistent_level`, exactly like the real unreal.World in Python."""


WORLD = _World()
PROFILE = Transform((8.0, 0.0, 7.0), (12.0, -6.0, 4.0))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli, "_CLIENT", [None])
    monkeypatch.setattr(cli, "_INSTANCE_TARGET", [None])


def _aim(monkeypatch, capsys, rig, *argv):
    def rc(func, params, project=None):
        if func == "InjectXRControllerPose":
            assert params["Hand"] == rig.hand.capitalize()
            return rig.inject(params)
        assert func == "GetXRControllerState", func
        hand = {"active": rig.injected is not None}
        if rig.injected:
            hand["grip"] = {"pos": rig.injected[0], "rot": dict(zip(("pitch", "yaw", "roll"), rig.injected[1]))}
        return json.dumps({"ok": True, "hands": {rig.hand: hand}})

    monkeypatch.setattr(cli, "_rc_call", rc)
    monkeypatch.setattr(cli, "_exec_probe", lambda code, args: rig.run(code))
    code = cli.main(["xr", "aim", "--hand", rig.hand, *argv])
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (code == 0) is body["ok"], body
    for _pos, rot in rig.poses:
        assert all(-180.0 <= v <= 180.0 for v in rot), rot
    assert len(rig.poses) <= 3, "one pose and at most two corrections"
    return body


# --- math --------------------------------------------------------------------------------------

@pytest.mark.parametrize("rot,x,y", [
    ((-90.0, 0.0, 0.0), (0, 0, -1), (0, 1, 0)), ((0.0, 90.0, 0.0), (0, 1, 0), (-1, 0, 0)),
    ((0.0, 0.0, 90.0), (1, 0, 0), (0, 0, -1)), ((30.0, 0.0, 0.0), (math.sqrt(0.75), 0, 0.5), (0, 1, 0)),
])
def test_axes_match_known_unreal_rotators(rot, x, y):
    axes = xr_aim.rot_axes(rot)
    assert axes[0] == pytest.approx(x, abs=1e-9) and axes[1] == pytest.approx(y, abs=1e-9)


def test_rotation_round_trip_stays_in_range():
    rng = random.Random(1)
    for _ in range(300):
        axes = xr_aim.rot_axes([rng.uniform(-1200, 1200) for _ in range(3)])
        rot = xr_aim.axes_rot(axes)
        assert all(-180.0 <= v <= 180.0 for v in rot)
        for a, b in zip(axes, xr_aim.rot_axes(rot)):
            assert a == pytest.approx(b, abs=1e-9)


@pytest.mark.parametrize("ray", [((0, 0, 0), (-90, 0, 0)), ((7.35, 0, -6.73), (-60, 0, 0)), ((3, -4, 5), (0, 0, 0))],
                         ids=["flat-fallback", "quest-aim", "forward"])
def test_solve_puts_the_ray_through_the_target(ray):
    rng = random.Random(2)
    for _ in range(300):
        pos = [rng.uniform(-50, 50) for _ in range(3)]
        d = [rng.gauss(0, 1) for _ in range(3)]
        n = xr_aim.length(d)
        target = [p + rng.uniform(40, 400) * c / n for p, c in zip(pos, d)]
        offset, d_hand = list(map(float, ray[0])), xr_aim.rot_axes(ray[1])[0]
        res = xr_aim.solve(pos, target, offset, d_hand, [0.0, 0.0, 1.0])
        hand = Transform(pos, res["rot"])
        assert xr_aim.ray_miss(hand.point(offset), hand.turn(d_hand), target) < 1e-6
        assert all(-180.0 <= v <= 180.0 for v in res["rot"])
        # Never on the pole, where a rotator (and VRExpansion's own conversion) loses the angle.
        assert abs(res["rot"][0]) < 89.95


def test_a_level_laser_keeps_the_fist_upright_and_off_the_pole():
    res = xr_aim.solve([0, 0, 0], [200, 0, 0], [0, 0, 0], xr_aim.rot_axes((-90, 0, 0))[0], [0, 0, 1])
    assert res["rot"][0] == pytest.approx(88.0, abs=0.01)
    assert Transform(rot=res["rot"]).axes[0][2] > 0.99


def test_calibrate_recovers_the_laser_in_the_hand_frame():
    hand = Transform((10, 20, 30), (25, -140, 70))
    d_hand = xr_aim.rot_axes((-60, 5, 0))[0]
    off, d = xr_aim.calibrate([10, 20, 30], [25, -140, 70], hand.point([7, 1, -6]), hand.turn(d_hand))
    assert off == pytest.approx([7, 1, -6]) and d == pytest.approx(d_hand)


def test_too_close_is_said():
    with pytest.raises(ValueError, match="too close"):
        xr_aim.solve([0, 0, 0], [5, 0, 0], [7, 0, -6], [1, 0, 0], [0, 0, 1])


# --- the whole call ----------------------------------------------------------------------------

@pytest.mark.parametrize("hand", ["left", "right"])
@pytest.mark.parametrize("uv", [(0.5, 0.5), (0.05, 0.1), (0.9, 0.75)])
def test_panel_spot_both_hands(monkeypatch, capsys, hand, uv):
    rig = Rig(hand, PROFILE)
    body = _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0.MenuPanelWidget", "--uv", f"{uv[0]},{uv[1]}")
    assert body["ok"], body
    assert body["hits"]["component"] == "MenuPanelWidget" and body["hits"]["uv"] == pytest.approx(uv, abs=0.005)
    assert body["corrections"] == 1, "the hidden profile offset costs one correction, no more"


@pytest.mark.parametrize("hand", ["left", "right"])
def test_a_hand_already_posed_needs_no_correction_and_stays_where_it_is(monkeypatch, capsys, hand):
    rig = Rig(hand, PROFILE)
    rig.inject({"Position": {"X": 30, "Y": 5, "Z": 125}, "Orientation": {"Pitch": 10, "Yaw": -30, "Roll": 80}})
    rig.poses.clear()
    body = _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor.MenuPanelWidget", "--uv", "0.2,0.4")
    assert body["ok"] and body["corrections"] == 0 and len(rig.poses) == 1
    assert body["pose"]["position"] == [30, 5, 125]
    assert body["actor"] == "VRMenuKioskActor_0"          # found by its class


@pytest.mark.parametrize("hand", ["left", "right"])
@pytest.mark.parametrize("at", ["BP_Lighter_C_0", "bp_lighter_c_0.lighter"])
def test_blueprint_actor_by_name(monkeypatch, capsys, hand, at):
    rig = Rig(hand, PROFILE, ray_rot=(-60, 0, 0), ray_loc=(7.35, 0, -6.73))
    body = _aim(monkeypatch, capsys, rig, "--at", at)
    assert body["ok"] and body["hits"]["actor"] == "BP_Lighter_C_0", body


def test_world_point_with_negative_numbers(monkeypatch, capsys):
    rig = Rig()
    p = rig.space.world().point([-150.0, 40.0, 120.0])
    body = _aim(monkeypatch, capsys, rig, "--at", *[repr(round(v, 3)) for v in p])
    assert body["ok"] and body["kind"] == "point" and body["miss_cm"] <= 0.1
    assert cli._glue_negative_vectors(["xr", "aim", "--at", "-1,-2,3"]) == ["xr", "aim", "--at=-1,-2,3"]
    assert cli._glue_negative_vectors(["input", "seq", "--at", "1", "2"]) == ["input", "seq", "--at", "1", "2"]


def test_blocked_target_fails_names_the_blocker_and_does_not_keep_trying(monkeypatch, capsys):
    rig = Rig()
    eye = rig.space.world().point([25.0, 18.0, 140.0])
    mid = [(a + b) / 2 for a, b in zip(eye, rig.mesh.world().loc)]
    crate = StaticMeshComponent("Crate", Transform(mid))
    crate.radius = 30.0
    SCENE.append(Actor("Crate_1", [crate]))
    body = _aim(monkeypatch, capsys, rig, "--at", "BP_Lighter_C_0", "--from", "25,18,140")
    assert not body["ok"] and body["hits"]["actor"] == "Crate_1" and "Crate_1" in body["error"]
    assert len(rig.poses) == 1


def test_item_that_ignores_the_visibility_channel_still_counts(monkeypatch, capsys):
    rig = Rig()
    rig.mesh.blocks = False
    assert _aim(monkeypatch, capsys, rig, "--at", "BP_Lighter_C_0")["ok"]


def test_laser_held_by_a_dev_command_is_not_a_pass(monkeypatch, capsys):
    rig = Rig()
    rig.laser.pinned = HitResult(rig.panel.spot((0.9, 0.9)), rig.kiosk, rig.panel)
    body = _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0", "--uv", "0.1,0.1")
    assert not body["ok"] and "dev command" in body["error"]


def test_laser_on_the_aim_controller_of_the_hand(monkeypatch, capsys):
    rig = Rig("left", PROFILE)
    aim = GripMotionControllerComponent("Left Aim Controller", Transform((2, 1, -3), (-20, 4, 0)), rig.ctrl)
    rig.laser._parent, rig.laser._n = aim, "MenuPointer"
    rig.pawn.comps.append(aim)
    body = _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0", "--uv", "0.3,0.6")
    assert body["ok"] and body["ray"]["source"] == "laser MenuPointer"


def test_laser_off_or_missing_or_short(monkeypatch, capsys):
    rig = Rig()
    rig.laser.active = False
    assert "switched off" in _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0")["error"]
    rig = Rig()
    rig.pawn.comps.remove(rig.laser)
    assert "no laser" in _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0")["error"]
    rig = Rig()
    rig.laser.interaction_distance = 40.0
    body = _aim(monkeypatch, capsys, rig, "--at", "VRMenuKioskActor_0")
    assert "40 cm long" in body["error"] and rig.poses == []


def test_hand_that_does_not_follow_is_said_after_one_pose(monkeypatch, capsys):
    rig = Rig()
    rig.follows = False
    body = _aim(monkeypatch, capsys, rig, "--at", "BP_Lighter_C_0")
    assert not body["ok"] and "did not follow" in body["error"] and len(rig.poses) == 1


def test_unknown_names_list_what_exists(monkeypatch, capsys):
    body = _aim(monkeypatch, capsys, Rig(), "--at", "BP_Lighter_C_0.Nope")
    assert "Flame" in body["error"] and "Lighter" in body["error"]
    body = _aim(monkeypatch, capsys, Rig(), "--at", "BP_Gone_C_4")
    assert "not found" in body["error"]


@pytest.mark.parametrize("argv", [
    ["--hand", "left"], ["--at", "X"], ["on", "--hand", "left", "--at", "X"], [],
    ["--hand", "left", "--at", "X", "--uv", "3,1"], ["--hand", "left", "--at", "X", "--uv", "0.5"],
    ["--hand", "left", "--at", "1,2,3", "--uv", "0.5,0.5"], ["--hand", "left", "--at", "X", "--client", "all"],
])
def test_wrong_arguments_touch_nothing(monkeypatch, capsys, argv):
    def boom(*a, **k):
        raise AssertionError("reached the editor")
    monkeypatch.setattr(cli, "_rc_call", boom)
    monkeypatch.setattr(cli, "_exec_probe", boom)
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    assert cli.main(["xr", "aim", *argv]) != 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["ok"] is False


# --- probe hygiene and lookup ------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{"target": "BP_Lighter_C_0"}, {"target": "VRMenuKioskActor_0", "uv": (0.2, 0.3)},
                                {"point": (1, 2, 3)}, {"target": "BP_Lighter_C_0.Flame"}],
                         ids=["actor", "panel", "point", "part"])
def test_probe_leaves_no_unreal_wrapper_behind(kw):
    """Same contract as test_xr_reach_wrapper_lifetime: freed by refcount alone, or the editor dies."""
    rig = Rig()
    code = xr_aim.aim_code("right", **kw)
    assert ".py" not in code
    gc.collect()
    LIVE.clear()
    was = gc.isenabled()
    gc.disable()
    try:
        res = rig.run(code)
        assert res["ok"] is True, res
        assert [type(r()).__name__ for r in LIVE if r() is not None] == []
        assert [k for k, v in rig.ns.items() if isinstance(v, _W)] == []
        assert rig.ns["_FA_CACHE"] == {} and rig.ns["_pawn"] is None
    finally:
        if was:
            gc.enable()


def test_lookup_reads_the_level_as_a_subobject_and_then_the_streamed_levels():
    rig = Rig()
    assert rig.run(xr_aim.aim_code("right", "BP_Lighter_C_0"))["actor"] == "BP_Lighter_C_0"
    assert rig.calls[:2] == ["PersistentLevel", "BP_Lighter_C_0"]
    rig.streamed.append(Actor("BP_Janitor_C_3", [StaticMeshComponent("Body", Transform((5, 5, 5)))]))
    assert rig.run(xr_aim.aim_code("right", "BP_Janitor_C_3"))["actor"] == "BP_Janitor_C_3"
