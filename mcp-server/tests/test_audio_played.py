"""`uap audio cursor` / `uap audio played`: did a one-shot sound start? (ClickUp 17tm46749xn)

Pinned: the wire call (CDO, function, parameters), --expect turning silence into a failure,
the ring-overflow warning, and that the plugin source really diffs active sounds per frame.
"""
import json
from pathlib import Path

import pytest

from unreal_agent_player import cli

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "Plugin/Source/UnrealAgentPlayerRuntime"


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _stub(monkeypatch, reply):
    seen = []

    def fake(object_path, func, params, project=None, *, needs):
        seen.append((object_path, func, params))
        return dict(reply)

    monkeypatch.setattr(cli, "_rc_object_json", fake)
    return seen


def test_cursor_calls_the_audio_library(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True, "cursor": 7})
    assert cli.main(["audio", "cursor"]) == 0
    assert seen[0][0] == "/Script/UnrealAgentPlayerRuntime.Default__UAPAudioWatchLibrary"
    assert seen[0][1] == "AudioCursor"
    assert _out(capsys)["cursor"] == 7


def test_played_passes_since_and_name(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True, "cursor": 9, "oldest_cursor": 1, "dropped": False,
                               "count": 1, "sounds": [{"sound": "/Game/SFX/Boing.Boing"}]})
    assert cli.main(["audio", "played", "--since", "5", "--name", "boing"]) == 0
    _, func, params = seen[0]
    assert func == "AudioStartedSince"
    assert params["AfterCursor"] == 5 and params["NameFilter"] == "boing"
    assert _out(capsys)["count"] == 1


def test_expect_fails_loudly_when_nothing_played(monkeypatch, capsys):
    _stub(monkeypatch, {"ok": True, "cursor": 5, "oldest_cursor": 1, "dropped": False,
                        "count": 0, "sounds": []})
    assert cli.main(["audio", "played", "--since", "5", "--name", "boing", "--expect", "1"]) == 1
    body = _out(capsys)
    assert body["ok"] is False and "expected at least 1" in body["error"]


def test_dropped_window_warns(monkeypatch, capsys):
    _stub(monkeypatch, {"ok": True, "cursor": 9000, "oldest_cursor": 5000, "dropped": True,
                        "count": 3, "sounds": []})
    assert cli.main(["audio", "played", "--since", "10"]) == 0
    assert "floor" in _out(capsys)["warning"]


def test_plugin_diffs_active_sounds_each_frame():
    cpp = (SRC / "Private/AgentAudioWatch.cpp").read_text(encoding="utf-8")
    assert "GetActiveSounds()" in cpp and "GetPlayOrder()" in cpp
    assert "AddTicker" in cpp
    mod = (SRC / "Private/UnrealAgentPlayerRuntimeModule.cpp").read_text(encoding="utf-8")
    assert "FUAPAudioWatch::Start();" in mod and "FUAPAudioWatch::Shutdown();" in mod
    lib = (SRC / "Public/UAPAudioWatchLibrary.h").read_text(encoding="utf-8")
    assert "AudioStartedSince" in lib and "AudioCursor" in lib
