"""`uap xr pose` says delivered:false when the pawn's hand never reads the fake controller [17tm466gfx4].

The plugin answers True for a pose it only STORED. On a flat debug pawn (hands parented to the
camera, bUseWithoutTracking) nothing moved and the answer still read as success. The editor-side
probe is run here against a fake `unreal`, so its rule is tested and not just its wiring.
"""

import contextlib
import io
import json
import sys
import types

import pytest

from unreal_agent_player import cli, xr_delivery, xr_reach


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")


class _Hand:
    def __init__(self, source, no_tracking=False, active=True, ticks=True):
        self.props = {"motion_source": source, "use_without_tracking": no_tracking}
        self.active, self.ticks = active, ticks

    def get_editor_property(self, name):
        return self.props[name]

    def is_active(self):
        return self.active

    def is_component_tick_enabled(self):
        return self.ticks

    def get_name(self):
        return self.props["motion_source"] + "Controller"


def _fake_unreal(hands, has_pawn=True):
    pawn = types.SimpleNamespace(
        get_class=lambda: types.SimpleNamespace(get_name=lambda: "BP_Pawn_C"),
        is_locally_controlled=lambda: True,
        get_components_by_class=lambda cls: list(hands))
    pc = types.SimpleNamespace(get_controlled_pawn=lambda: pawn if has_pawn else None)
    return types.SimpleNamespace(
        World=object, MotionControllerComponent=object,
        GameplayStatics=types.SimpleNamespace(get_player_controller=lambda w, i: pc))


def _probe(monkeypatch, hand, unreal):
    monkeypatch.setitem(sys.modules, "unreal", unreal)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(xr_delivery.delivery_code(hand), {"UAP_WORLD": object()})  # noqa: S102
    return xr_reach.parse_probe([buf.getvalue()])


def test_flat_pawn_hand_is_not_delivered(monkeypatch):
    unreal = _fake_unreal([_Hand("Left", no_tracking=True), _Hand("Right", no_tracking=True)])
    v = xr_delivery.verdict(_probe(monkeypatch, "right", unreal))
    assert v["delivered"] is False and "bUseWithoutTracking" in v["delivery_note"]


def test_tracked_hand_is_delivered(monkeypatch):
    unreal = _fake_unreal([_Hand("LeftGrip"), _Hand("RightGrip")])
    for hand in ("left", "right"):
        assert xr_delivery.verdict(_probe(monkeypatch, hand, unreal))["delivered"] is True


@pytest.mark.parametrize("hands", [[], [_Hand("Left")], [_Hand("Right", ticks=False)],
                                   [_Hand("Right", active=False)]])
def test_no_polling_right_hand_is_not_delivered(monkeypatch, hands):
    assert xr_delivery.verdict(_probe(monkeypatch, "right", _fake_unreal(hands)))["delivered"] is False


def test_no_pawn_is_not_delivered(monkeypatch):
    v = xr_delivery.verdict(_probe(monkeypatch, "left", _fake_unreal([], has_pawn=False)))
    assert v["delivered"] is False and "no pawn" in v["delivery_note"]


def _run(monkeypatch, capsys, probe, argv=("xr", "pose", "right", "1", "2", "3")):
    monkeypatch.setattr(cli, "_rc_call", lambda func, params, project=None: True)
    monkeypatch.setattr(cli, "_exec_probe", lambda code, args: probe)
    rc = cli.main(list(argv))
    return rc, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_fails_the_pose_that_reaches_no_hand(monkeypatch, capsys):
    rc, body = _run(monkeypatch, capsys,
                    {"ok": True, "delivered": False, "pawn": "BP_Flat_C", "reason": "flat"})
    assert rc == 1 and body["ok"] is False and body["delivered"] is False
    assert "NOT delivered" in body["error"] and "flat" in body["error"]


def test_cli_pose_before_the_pawn_exists_is_stored_not_an_error(monkeypatch, capsys):
    rc, body = _run(monkeypatch, capsys, {"ok": True, "delivered": False, "reason": "no PIE world"})
    assert rc == 0 and body["ok"] and body["delivered"] is False


def test_cli_delivered_pose_is_ok(monkeypatch, capsys):
    rc, body = _run(monkeypatch, capsys, {"ok": True, "delivered": True})
    assert rc == 0 and body["ok"] and body["delivered"] is True


def test_cli_unreadable_pawn_is_unknown_not_true(monkeypatch, capsys):
    rc, body = _run(monkeypatch, capsys, {"ok": False, "error": "no editor"})
    assert rc == 0 and body["delivered"] is None and "no editor" in body["delivery_note"]


def test_cli_untracked_is_not_delivered_and_not_an_error(monkeypatch, capsys):
    rc, body = _run(monkeypatch, capsys, {"ok": True, "delivered": True},
                    ("xr", "pose", "right", "1", "2", "3", "--untracked"))
    assert rc == 0 and body["delivered"] is False
