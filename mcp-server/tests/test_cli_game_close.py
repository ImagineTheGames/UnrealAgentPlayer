"""`uap game close`: in-engine window close of a -game client (17tm46799m0)."""

import json

import pytest

from unreal_agent_player import cli


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "P.uproject"))   # client log lookup stays in tmp


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_close_calls_plugin_verb(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "_resolve_instance_target",
                        lambda i, p, *_a: {"port": 30121, "preset": "x", "pid": 1, "role": "game"})

    def fake(func, params, project=None):
        calls.append(func)
        return json.dumps({"ok": True, "scheduled": True, "window_title": "SchoolsOut"})

    monkeypatch.setattr(cli, "_rc_call", fake)
    rc = cli.main(["game", "close", "--instance", "pid:1"])
    out = _out(capsys)
    assert rc == 0 and out["ok"] and out["scheduled"]
    assert calls == ["CloseGameWindow"]


def test_close_refuses_without_instance(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: pytest.fail("must not call"))
    rc = cli.main(["game", "close"])
    out = _out(capsys)
    assert rc == 1 and not out["ok"] and "--instance" in out["error"]


def test_close_relays_plugin_refusal(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_resolve_instance_target",
                        lambda i, p, *_a: {"port": 1, "preset": "x", "pid": 1, "role": "game"})
    monkeypatch.setattr(cli, "_rc_call", lambda *a, **k: json.dumps({"ok": False, "error": "editor"}))
    rc = cli.main(["game", "close", "--instance", "pid:1"])
    assert rc == 1 and _out(capsys)["error"] == "editor"


def test_reach_on_game_client_uses_runtime_probe(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_resolve_instance_target",
                        lambda i, p, *_a: {"port": 1, "preset": "x", "pid": 1, "role": "game"})
    monkeypatch.setattr(cli, "_exec_probe", lambda *a, **k: pytest.fail("no editor python in -game"))
    monkeypatch.setattr(cli, "_REACH_SETTLE_S", 0)
    state = {"grab": [10.0, 0.0, 0.0]}
    calls = []

    def probe(func, params, project=None, *, needs=None):
        calls.append((func, params))
        return {"ok": True, "actor": "Ball", "target_how": "actor location", "target": [0.0, 0.0, 0.0],
                "grab": list(state["grab"]), "grab_component": "GrabSphere", "grab_radius": 5.0,
                "controller": "GripR", "delta_tracking": [-10.0, 0.0, 0.0],
                "ctrl_rel_loc": [1.0, 2.0, 3.0], "ctrl_rel_rot": [0.0, 0.0, 0.0]}

    def rc(func, params, project=None):
        assert func == "InjectXRControllerPose"
        state["grab"] = [0.0, 0.0, 0.0]
        return True

    monkeypatch.setattr(cli, "_rc_json", probe)
    monkeypatch.setattr(cli, "_rc_call", rc)
    rc_code = cli.main(["xr", "reach", "right", "Ball", "--instance", "pid:1"])
    out = _out(capsys)
    assert rc_code == 0 and out["reached"] and out["actor"] == "Ball"
    assert calls[0] == ("ReachProbe", {"Hand": "right", "Target": "Ball", "OffsetCsv": ""})


def test_reach_game_probe_passes_offset(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_resolve_instance_target",
                        lambda i, p, *_a: {"port": 1, "preset": "x", "pid": 1, "role": "game"})
    seen = {}

    def probe(func, params, project=None, *, needs=None):
        seen.update(params)
        return {"ok": False, "error": "stop"}

    monkeypatch.setattr(cli, "_rc_json", probe)
    cli.main(["xr", "reach", "left", "Ball.Mesh", "--offset", "1,2,3", "--instance", "pid:1"])
    assert seen["OffsetCsv"] == "1.0,2.0,3.0" and seen["Hand"] == "left"
    assert _out(capsys)["error"] == "stop"


def test_close_waits_for_seamless_travel_before_closing(monkeypatch, capsys, tmp_path):
    """17tm467bnqy: the in-engine close must not fire while the client is mid seamless travel."""
    import os
    logs = tmp_path / "Saved" / "Logs"
    logs.mkdir(parents=True)
    (logs / "SchoolsOut_2.log").write_text(
        "LogInit: Command Line: -game -UAPRCPort=30133\nLogWorld: SeamlessTravel to: /Game/Maps/Hub\n",
        encoding="utf-8")
    monkeypatch.setattr(cli, "_resolve_instance_target",
                        lambda i, p, *_a: {"port": 30133, "preset": "x", "pid": os.getpid(), "role": "game"})
    from unreal_agent_player import client_shutdown as cs
    order = []
    reads = {"n": 0}
    real_read = cs.read_log

    def read(path):
        text = real_read(path)
        reads["n"] += 1
        if reads["n"] >= 3:      # the client arrives after a couple of polls
            text += "LogWorld: Bringing World /Game/Maps/Hub up for play\n"
        return text

    real_settle = cs.settle_before_stop

    async def settle(*a, **k):
        notes = await real_settle(*a, poll=0, read=read, **k)
        order.append("settled")
        return notes

    monkeypatch.setattr(cs, "settle_before_stop", settle)

    def fake(func, params, project=None):
        order.append(func)
        return json.dumps({"ok": True, "scheduled": True})

    monkeypatch.setattr(cli, "_rc_call", fake)
    rc = cli.main(["game", "close", "--instance", "pid:1"])
    out = _out(capsys)
    assert rc == 0 and out["ok"]
    assert order == ["settled", "CloseGameWindow"]
    assert out["notes"] == ["settle: seamless travel finished"]
