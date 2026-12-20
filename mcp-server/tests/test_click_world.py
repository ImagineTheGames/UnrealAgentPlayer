"""`uap click --world`: pressing a world-space (VR menu) widget on the flat pawn [17tm467hjmt]."""

import json

import pytest

from unreal_agent_player import cli


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _stub(monkeypatch, reply):
    seen = []

    def fake(func, params, project=None):
        seen.append((func, params))
        return json.dumps(reply)

    monkeypatch.setattr(cli, "_rc_call", fake)
    return seen


def test_world_click_sends_label_and_empty_index(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True, "clicked": True, "over_interactable": True})
    assert cli.main(["click", "Installed", "--world"]) == 0
    assert _out(capsys)["clicked"] is True
    func, params = seen[0]
    assert func == "ClickWorldWidget"
    assert params["Label"] == "Installed" and params["Action"] == "click"
    assert params["Index"] == ""          # omitted must not arrive as 0


def test_index_and_hover_and_list_are_forwarded(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True, "clicked": False})
    assert cli.main(["click", "Play", "--world", "--index", "3", "--hover"]) == 0
    assert seen[-1][1] == {"Label": "Play", "Index": "3", "Action": "hover"}
    assert cli.main(["click", "--world", "--list"]) == 0
    assert seen[-1][1]["Action"] == "list"


def test_plugin_refusal_makes_exit_1_and_is_relayed(monkeypatch, capsys):
    _stub(monkeypatch, {"ok": False, "clicked": False, "error": "2 widgets read 'Play'"})
    assert cli.main(["click", "Play", "--world"]) == 1
    assert "2 widgets" in _out(capsys)["error"]


def test_world_click_without_label_sends_nothing(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True})
    assert cli.main(["click", "--world"]) == 1
    assert seen == [] and "LABEL" in _out(capsys)["error"]


def test_plain_click_without_label_is_refused(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True})
    assert cli.main(["click"]) == 1
    assert seen == []


@pytest.mark.parametrize("label", ["Accept all", "Decline all", "Remove", "Block"])
def test_guarded_social_button_not_pressed_in_world_mode(monkeypatch, capsys, label):
    seen = _stub(monkeypatch, {"ok": True})
    assert cli.main(["click", label, "--world"]) == 1
    assert _out(capsys)["refused"] == "social-guard"
    assert seen == []


def test_client_all_is_refused(monkeypatch, capsys):
    seen = _stub(monkeypatch, {"ok": True})
    assert cli.main(["click", "Play", "--world", "--client", "all"]) == 1
    assert seen == []


def test_verb_is_client_capable():
    assert "ClickWorldWidget" in cli._CLIENT_VERBS
