"""`uap sample read` flags stale / constant series (17tm466fv0v)."""

import json

import pytest

from unreal_agent_player import cli


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])



def _read(monkeypatch, capsys, payload):
    monkeypatch.setattr(cli, "_rc_require", lambda *a, **k: json.dumps(payload))
    rc = cli.main(["sample", "read"])
    return rc, _out(capsys)


def _series(vals, **extra):
    return {"ok": True, "active": False, "count": len(vals),
            "samples": [{"t": i / 60, "v": v} for i, v in enumerate(vals)], **extra}


def test_constant_series_is_flagged(monkeypatch, capsys):
    _rc, out = _read(monkeypatch, capsys, _series([-29.05] * 40))
    assert _rc == 0 and any(w.startswith("CONSTANT") for w in out["warnings"])


def test_world_ended_series_is_flagged_stale(monkeypatch, capsys):
    _rc, out = _read(monkeypatch, capsys, _series(list(range(20)), world_ended=True))
    assert any(w.startswith("STALE") for w in out["warnings"])


def test_moving_live_series_has_no_warning(monkeypatch, capsys):
    _rc, out = _read(monkeypatch, capsys, _series([float(i) for i in range(20)]))
    assert "warnings" not in out


def test_destroyed_object_is_flagged_stale(monkeypatch, capsys):
    _rc, out = _read(monkeypatch, capsys, _series(list(range(20)), object_gone=True))
    assert any(w.startswith("STALE") and "no longer exists" in w for w in out["warnings"])


def test_ended_world_is_not_reported_twice(monkeypatch, capsys):
    _rc, out = _read(monkeypatch, capsys,
                     _series(list(range(20)), world_ended=True, object_gone=True))
    assert len([w for w in out["warnings"] if w.startswith("STALE")]) == 1


def test_failed_read_mid_series_is_flagged(monkeypatch, capsys):
    # A moving actor destroyed mid-window: samples vary, so CONSTANT cannot catch it.
    _rc, out = _read(monkeypatch, capsys,
                     _series(list(range(20)), last_error="object no longer valid"))
    assert any(w.startswith("READ FAILED") and "object no longer valid" in w
               for w in out["warnings"])


def test_waiting_sample_carries_the_same_warnings(monkeypatch, capsys):
    payload = _series(list(range(20)), last_error="object no longer valid")
    monkeypatch.setattr(cli, "_rc_require", lambda *a, **k: json.dumps(payload))
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    cli.main(["sample", "start", "SomeActor", "WorldLocation", "--seconds", "1"])
    assert any(w.startswith("READ FAILED") for w in _out(capsys)["warnings"])
