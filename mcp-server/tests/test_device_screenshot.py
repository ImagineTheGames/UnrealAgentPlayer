"""`uap device screenshot` / `report screenshot --source device:...`: Quest + Frame captures with
provenance uap verified itself, and the report-finish gate that accepts them."""
import json
import struct
import zlib

import pytest

from unreal_agent_player import cli
from unreal_agent_player import device_capture as dc
from unreal_agent_player.cli import build_parser
from unreal_agent_player.reporting.session import ReportSession


def _png_bytes(w=128, h=128, varied=True) -> bytes:
    def px(x, y):
        return bytes(((x * 8 + y) % 256, (y * 8) % 256, 90)) if varied else bytes(3)

    raw = b"".join(bytes(1) + b"".join(px(x, y) for x in range(w)) for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (dc.PNG_SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


SERIAL = "2G0YC1ZG6G06XS"
DUMPSYS = ("  topResumedActivity=ActivityRecord{1 u0 com.imaginegames.schoolsoutvr/"
           "com.epicgames.unreal.GameActivity t12}\n")


def _fake_adb(calls, png=None, serial=SERIAL, state="device"):
    png = _png_bytes() if png is None else png

    def run(cmd, timeout=30.0):
        calls.append(cmd)
        if "get-state" in cmd:
            return state.encode()
        if "get-serialno" in cmd:
            return serial.encode()
        if "screencap" in cmd:
            return png
        if "dumpsys" in cmd:
            return DUMPSYS.encode()
        raise AssertionError(cmd)
    return run


def test_parse_source_accepts_only_device_specs():
    assert dc.parse_source("device:quest:ABC") == ("quest", "ABC")
    assert dc.parse_source("device:frame:steamos@frame") == ("frame", "steamos@frame")
    for bad in ("editor:Foo", "device:quest:", "device:tv:1", "", "quest:ABC"):
        with pytest.raises(dc.DeviceError):
            dc.parse_source(bad)


def test_parse_foreground():
    fg = dc.parse_foreground(DUMPSYS)
    assert fg == {"package": "com.imaginegames.schoolsoutvr", "activity": "com.epicgames.unreal.GameActivity"}
    assert dc.parse_foreground("nothing")["package"] is None


def test_capture_quest_stamps_source(monkeypatch):
    calls = []
    monkeypatch.setattr(dc, "_run", _fake_adb(calls))
    png, stamp = dc.capture_quest(SERIAL)
    assert png.startswith(dc.PNG_SIG)
    assert stamp["kind"] == "device" and stamp["verified"] is True
    assert stamp["id"] == SERIAL and stamp["foreground_package"] == "com.imaginegames.schoolsoutvr"
    assert dc.provenance(stamp) == f"device:quest:{SERIAL}"
    assert ["adb", "-s", SERIAL, "exec-out", "screencap", "-p"] in calls


def test_capture_quest_refuses_wrong_serial_and_offline(monkeypatch):
    monkeypatch.setattr(dc, "_run", _fake_adb([], serial="OTHER"))
    with pytest.raises(dc.DeviceError, match="answered"):
        dc.capture_quest(SERIAL)
    monkeypatch.setattr(dc, "_run", _fake_adb([], state="offline"))
    with pytest.raises(dc.DeviceError, match="offline"):
        dc.capture_quest(SERIAL)


def test_capture_quest_refuses_non_png(monkeypatch):
    monkeypatch.setattr(dc, "_run", _fake_adb([], png=b"garbage"))
    with pytest.raises(dc.DeviceError, match="PNG"):
        dc.capture_quest(SERIAL)


def test_capture_frame_uses_ssh_and_env_override(monkeypatch):
    seen = []

    def run(cmd, timeout=30.0):
        seen.append(cmd)
        return b"frame" if cmd[-1] == "hostname" else _png_bytes()

    monkeypatch.setattr(dc, "_run", run)
    monkeypatch.setenv("UAP_FRAME_SHOT_CMD", "my-shot -")
    _png, stamp = dc.capture_frame("steamos@frame")
    assert stamp["platform"] == "frame" and stamp["verified"] is True
    assert seen[0][0] == "ssh" and "BatchMode=yes" in seen[0] and seen[0][-1] == "my-shot -"


def test_parser_routes_and_help_lists_verb(capsys):
    args = build_parser().parse_args(["device", "screenshot", "/x/a.png", "--quest", SERIAL])
    assert args.func is cli._device and args.quest == SERIAL
    args = build_parser().parse_args(["report", "screenshot", "--source", f"device:quest:{SERIAL}"])
    assert args.func is cli._report_screenshot and args.file is None
    assert "device screenshot" in cli._HELP_INDEX
    assert cli.main(["help", "device"]) == 0
    assert "uap device screenshot" in capsys.readouterr().out


def test_device_requires_exactly_one_target(capsys):
    args = build_parser().parse_args(["device", "screenshot", "/x/a.png"])
    assert cli._device(args) == 2
    assert "exactly one" in capsys.readouterr().out


def _mk(tmp_path, project="SchoolsOutVR"):
    return ReportSession(task="t", run_dir=tmp_path / "run", quote="q", project=project)


def test_device_shot_attaches_and_passes_gate(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dc, "_run", _fake_adb([]))
    s = _mk(tmp_path)
    monkeypatch.setattr(cli, "_report_for_attach", lambda agent: (s, None))
    out = tmp_path / "shot.png"
    args = build_parser().parse_args(["device", "screenshot", str(out), "--quest", SERIAL,
                                      "--caption", "de onboarding"])
    assert cli._device(args) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] and body["provenance"] == f"device:quest:{SERIAL}" and body["attached"]
    shot = s.screenshots[0]
    assert shot["source"]["kind"] == "device" and shot["source"]["verified"] is True
    s.finish("pass", "ok")
    assert s.status == "pass"


def test_report_screenshot_source_captures_itself_into_report_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dc, "_run", _fake_adb([]))
    s = _mk(tmp_path)
    monkeypatch.setattr(cli, "_report_for_attach", lambda agent: (s, None))
    args = build_parser().parse_args(["report", "screenshot", "--source", f"device:quest:{SERIAL}"])
    assert cli._report_screenshot(args) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] and body["path"].startswith(str(s.run_dir))
    s.finish("pass", "ok")
    assert s.status == "pass"


def test_hand_typed_source_without_device_is_refused(tmp_path, monkeypatch, capsys):
    s = _mk(tmp_path)
    monkeypatch.setattr(cli, "_report_for_attach", lambda agent: (s, None))
    args = build_parser().parse_args(["report", "screenshot", "--source", "device:tv:1"])
    assert cli._report_screenshot(args) == 2
    assert s.screenshots == []


def test_failed_capture_attaches_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dc, "_run", _fake_adb([], state="offline"))
    s = _mk(tmp_path)
    monkeypatch.setattr(cli, "_report_for_attach", lambda agent: (s, None))
    args = build_parser().parse_args(["device", "screenshot", str(tmp_path / "a.png"), "--quest", SERIAL])
    assert cli._device(args) == 1
    assert s.screenshots == []


def test_blank_device_frame_not_attached(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dc, "_run", _fake_adb([], png=_png_bytes(varied=False)))
    s = _mk(tmp_path)
    monkeypatch.setattr(cli, "_report_for_attach", lambda agent: (s, None))
    args = build_parser().parse_args(["device", "screenshot", str(tmp_path / "a.png"), "--quest", SERIAL])
    assert cli._device(args) == 1
    assert "BLANK" in json.loads(capsys.readouterr().out)["error"]
    assert s.screenshots == []


def test_file_with_no_provenance_still_fails(tmp_path):
    src = tmp_path / "x.png"
    src.write_bytes(_png_bytes())
    s = _mk(tmp_path)
    s.add_screenshot(str(src), "manual")                      # plain attach: no source
    s.finish("pass", "ok")
    assert s.status == "fail"


def test_spoofed_unverified_device_source_fails(tmp_path):
    src = tmp_path / "x.png"
    src.write_bytes(_png_bytes())
    s = _mk(tmp_path)
    s.add_screenshot(str(src), "spoof", provenance="device:quest:X",
                     source={"kind": "device", "platform": "quest", "id": "X"})  # no verified flag
    s.finish("pass", "ok")
    assert s.status == "fail"
