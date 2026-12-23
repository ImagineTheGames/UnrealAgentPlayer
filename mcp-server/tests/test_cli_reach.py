"""release-by-name, `uap xr release`, `uap xr reach`, `uap screenshot --head-at/--head`.

Found by verify job febe8869 (Rocket Club): releasing the left trigger dropped the right grip, the
right-hand grab on a cap missed for want of a hand-to-item alignment, and a VR-pawn screenshot
showed the floor.
"""

import json

import pytest

from unreal_agent_player import cli, xr_reach


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _wire(monkeypatch):
    calls = []

    def fake(func, params, project=None):
        calls.append((func, params))
        if func == "ReleaseHeldInput":
            return json.dumps({"ok": True, "key": params["KeyName"], "released": 1})
        if func == "InjectXRControllerPose":
            return True
        if func == "GetXRControllerState":
            return json.dumps({"ok": True, "head": {}})
        raise AssertionError(func)

    monkeypatch.setattr(cli, "_rc_call", fake)
    return calls


# --- release ---------------------------------------------------------------------------

def test_two_hand_hold_releasing_one_key_sends_only_that_key(monkeypatch, capsys):
    calls = _wire(monkeypatch)
    assert cli.main(["input", "release", "OculusTouch_Left_Trigger_Axis"]) == 0
    # An _Axis key drags its paired _Click with it (17tm4670dm4); nothing else is sent.
    assert calls == [("ReleaseHeldInput", {"KeyName": "OculusTouch_Left_Trigger_Axis"}),
                     ("ReleaseHeldInput", {"KeyName": "OculusTouch_Left_Trigger_Click"})]


def test_releasing_a_grip_axis_also_releases_its_click(monkeypatch, capsys):
    """17tm4670dm4: the axis alone left the _Click key held, so the hand stayed closed."""
    calls = _wire(monkeypatch)
    assert cli.main(["input", "release", "OculusTouch_Right_Grip_Axis"]) == 0
    assert [c[1]["KeyName"] for c in calls] == ["OculusTouch_Right_Grip_Axis",
                                                "OculusTouch_Right_Grip_Click"]
    assert _out(capsys)["also_released"] == "OculusTouch_Right_Grip_Click"


def test_releasing_a_click_or_other_key_sends_only_that_key(monkeypatch, capsys):
    calls = _wire(monkeypatch)
    assert cli.main(["input", "release", "OculusTouch_Right_Grip_Click"]) == 0
    assert cli.main(["input", "release", "OculusTouch_Right_Thumbstick_Y"]) == 0
    assert [c[1]["KeyName"] for c in calls] == ["OculusTouch_Right_Grip_Click",
                                                "OculusTouch_Right_Thumbstick_Y"]


def test_bare_release_is_refused_and_sends_nothing(monkeypatch, capsys):
    calls = _wire(monkeypatch)
    assert cli.main(["input", "release"]) == 1
    assert calls == []
    assert "--all" in _out(capsys)["error"]


def test_release_all_is_explicit(monkeypatch, capsys):
    calls = _wire(monkeypatch)
    assert cli.main(["input", "release", "--all"]) == 0
    assert calls == [("ReleaseHeldInput", {"KeyName": ""})]


def test_xr_release_names_one_hand_control_axis_and_click_only(monkeypatch, capsys):
    calls = _wire(monkeypatch)
    assert cli.main(["xr", "release", "left", "trigger"]) == 0
    assert [c[1]["KeyName"] for c in calls] == ["OculusTouch_Left_Trigger_Axis",
                                                "OculusTouch_Left_Trigger_Click"]
    assert all("Right" not in c[1]["KeyName"] and c[1]["KeyName"] != "" for c in calls)


# --- reach -----------------------------------------------------------------------------

class _FakeHand:
    """The hand as the editor sees it: grab sphere = injected pose + a fixed unknown offset."""

    def __init__(self, target, offset=(8.0, 0.0, 7.0)):
        self.target, self.offset, self.pose = list(target), offset, [0.0, 0.0, 0.0]

    def probe(self, *_a, **_k):
        grab = [p + o for p, o in zip(self.pose, self.offset)]
        return {"ok": True, "actor": "SORocketItem_6", "target_how": "actor bounds centre",
                "target": self.target, "grab": grab, "grab_component": "GrabSphereRight",
                "grab_radius": 4.0,
                "delta_tracking": [t - g for t, g in zip(self.target, grab)],
                "ctrl_rel_loc": list(self.pose), "ctrl_rel_rot": [0.0, 0.0, 0.0]}


def _reach_wire(monkeypatch, hand):
    poses = []

    def fake(func, params, project=None):
        assert func == "InjectXRControllerPose"
        p = params["Position"]
        hand.pose = [p["X"], p["Y"], p["Z"]]
        poses.append((params["Hand"], hand.pose))
        return True

    monkeypatch.setattr(cli, "_rc_call", fake)
    monkeypatch.setattr(cli, "_exec_probe", lambda code, args: hand.probe())
    return poses


@pytest.mark.parametrize("side,name", [("left", "Left"), ("right", "Right")])
def test_reach_closes_the_loop_despite_an_unknown_hand_offset(monkeypatch, capsys, side, name):
    hand = _FakeHand([100.0, -20.0, 95.0])
    poses = _reach_wire(monkeypatch, hand)
    assert cli.main(["xr", "reach", side, "SORocketItem_6"]) == 0
    body = _out(capsys)
    assert body["reached"] is True and body["distance_cm"] <= 2.0
    assert poses and poses[0][0] == name
    assert body["grab_component"] == "GrabSphereRight"


def test_reach_that_cannot_close_is_a_failure_with_the_distance(monkeypatch, capsys):
    hand = _FakeHand([100.0, 0.0, 95.0])
    _reach_wire(monkeypatch, hand)
    monkeypatch.setattr(cli, "_exec_probe", lambda c, a: {**hand.probe(), "grab": [0.0, 0.0, 0.0],
                                                          "delta_tracking": [1.0, 0.0, 0.0]})
    assert cli.main(["xr", "reach", "right", "Cap", "--iterations", "2"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["distance_cm"] > 90 and "clamping" in body["error"]


def test_reach_probe_failure_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_exec_probe",
                        lambda c, a: {"ok": False, "error": "target actor 'X' matched 0 actors: []"})
    assert cli.main(["xr", "reach", "left", "X"]) == 1
    assert "matched 0" in _out(capsys)["error"]


def test_reach_offset_goes_into_the_probe_script(monkeypatch, capsys):
    hand = _FakeHand([100.0, 0.0, 95.0])
    _reach_wire(monkeypatch, hand)
    seen = []
    monkeypatch.setattr(cli, "_exec_probe", lambda code, args: seen.append(code) or hand.probe())
    assert cli.main(["xr", "reach", "left", "Tablet.Mesh", "--offset", "0,-24,11.7"]) == 0
    assert seen and all("_off = (0.0, -24.0, 11.7)" in c for c in seen)


def test_reach_without_offset_keeps_the_old_probe(monkeypatch, capsys):
    assert "_off = None" in xr_reach.reach_code("left", "Cap")


@pytest.mark.parametrize("bad", ["1,2", "a,b,c", "1,2,3,4"])
def test_reach_offset_must_be_three_numbers(monkeypatch, capsys, bad):
    _wire(monkeypatch)
    monkeypatch.setattr(cli, "_exec_probe", lambda c, a: pytest.fail("probe must not run"))
    assert cli.main(["xr", "reach", "left", "Cap", "--offset", bad]) == 1
    assert "--offset" in capsys.readouterr().out


def test_probe_scripts_are_safe_for_remote_exec():
    for code in (xr_reach.reach_code("left", 'Actor.Comp"x', (1, 2, 3)), xr_reach.look_code("A", 170)):
        compile(code, "probe", "exec")
        assert ".py" not in code.replace("UAP_XR_PROBE", "")


def test_parse_probe_takes_the_marker_line():
    line = xr_reach.MARK + json.dumps({"ok": True, "n": 1})
    assert xr_reach.parse_probe(["noise", line]) == {"ok": True, "n": 1}
    assert xr_reach.parse_probe(["nothing"])["ok"] is False


# --- screenshot head -------------------------------------------------------------------

def test_look_at_sets_the_head_before_the_capture(monkeypatch, capsys, tmp_path):
    calls = _wire(monkeypatch)
    monkeypatch.setattr(cli, "_exec_probe", lambda c, a: {"ok": True, "pitch": -12.5, "yaw": 30.0,
                                                          "actor": "SORocketItem_6"})
    order = []
    monkeypatch.setattr(cli, "_wants_level_viewport", lambda a: order.append("shot") or True)
    monkeypatch.setattr(cli, "_screenshot_level_viewport",
                        lambda a, p: {"ok": True, "exists": True, "file": p})
    assert cli.main(["screenshot", str(tmp_path / "a.png"), "--head-at", "SORocketItem_6"]) == 0
    pose = [c for c in calls if c[0] == "InjectXRControllerPose"][-1][1]
    assert pose["Hand"] == "Head" and pose["Position"]["Z"] == 170.0
    assert pose["Orientation"]["Pitch"] == -12.5 and pose["Orientation"]["Yaw"] == 30.0
    assert _out(capsys)["head_pose"]["looking_at"] == "SORocketItem_6"


# --- reach: lagging and non-following hands (17tm467gg38) ---------------------------------

class _LagHand(_FakeHand):
    """The hand reaches only half the way to the injected pose per probe, as a hand-follow lag does."""

    def __init__(self, target, offset=(8.0, 0.0, 7.0)):
        super().__init__(target, offset)
        self.cmd = [0.0, 0.0, 0.0]
        self.live = [0.0, 0.0, 0.0]

    def probe(self, *_a, **_k):
        self.live = [l + (c - l) * 0.5 for l, c in zip(self.live, self.cmd)]
        self.pose = self.live
        return super().probe()


def test_reach_converges_with_a_lagging_hand_without_winding_up(monkeypatch, capsys):
    hand = _LagHand([100.0, -20.0, 95.0])
    sent = []

    def fake(func, params, project=None):
        p = params["Position"]
        hand.cmd = [p["X"], p["Y"], p["Z"]]
        sent.append(hand.cmd)
        return True

    monkeypatch.setattr(cli, "_rc_call", fake)
    monkeypatch.setattr(cli, "_exec_probe", lambda code, args: hand.probe())
    assert cli.main(["xr", "reach", "right", "SOHubPromSmokeMachine_1.PressButton"]) == 0
    body = _out(capsys)
    assert body["reached"] is True
    # The commanded pose lands on the exact answer (target minus the hand offset): no overshoot.
    assert all(abs(c - e) < 2.0 for c, e in zip(sent[-1], [92.0, -20.0, 88.0]))


def test_reach_stops_early_and_says_so_when_the_hand_ignores_the_pose(monkeypatch, capsys):
    hand = _FakeHand([100.0, 0.0, 95.0])
    _reach_wire(monkeypatch, hand)
    frozen = hand.probe()
    monkeypatch.setattr(cli, "_exec_probe", lambda c, a: dict(frozen))
    assert cli.main(["xr", "reach", "right", "Btn", "--iterations", "12"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["iterations"] == 2
    assert "not following" in body["error"]
    # No wound-up pose is reported: it is the starting pose again.
    assert body["pose"] == [0.0, 0.0, 0.0]
