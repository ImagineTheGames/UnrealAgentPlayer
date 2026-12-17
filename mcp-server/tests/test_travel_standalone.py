"""open/travel/ClientTravel on a standalone -game client (17tm467e349).

A -game client has its own world and no editor to crash, so travel console commands must pass
with --instance at it. The editor without PIE keeps the refusal.
"""

import pytest

from unreal_agent_player import cli

GAME = {"port": 30099, "preset": "UAP_RuntimePreset", "pid": 4242, "role": "game"}
TRAVEL = ["open /Game/Maps/Hub", "ClientTravel /Game/Maps/Hub", "servertravel Hub", "travel Hub?listen"]


def _fake(monkeypatch, in_pie=False):
    sent = []

    def fake(func, params, project=None):
        sent.append(func)
        return in_pie if func == "IsInPIE" else ""

    monkeypatch.setattr(cli, "_rc_call", fake)
    return sent


@pytest.mark.parametrize("cmd", TRAVEL)
def test_game_target_allows_travel(monkeypatch, cmd):
    sent = _fake(monkeypatch)
    monkeypatch.setattr(cli, "_RC_TARGET", [GAME])
    assert cli._net_emulation_refusal(cmd, None, scan=False) is None
    assert not sent


@pytest.mark.parametrize("cmd", TRAVEL)
def test_editor_without_pie_refuses_travel_and_hints_instance(monkeypatch, cmd):
    _fake(monkeypatch, in_pie=False)
    monkeypatch.setattr(cli, "_RC_TARGET", [None])
    msg = cli._net_emulation_refusal(cmd, None, scan=False)
    assert "needs a live PIE world" in msg and "--instance pid:" in msg
