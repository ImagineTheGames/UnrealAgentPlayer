"""`uap click` can name ONE of several controls that read the same label [17tm466g08h]."""
from __future__ import annotations

import json

import pytest

from unreal_agent_player import cli


def _e(index, text, x, y):
    return {"index": index, "text": text, "x": x, "y": y, "focused": False, "enabled": True}


# Two stepper rows: each has its own `<` and `>`.
_STEPPERS = [_e(0, "Turn Speed", 100, 200), _e(1, "<", 300, 200), _e(2, ">", 400, 200),
             _e(3, "Volume", 100, 260), _e(4, "<", 300, 260), _e(5, ">", 400, 260)]


def _stub(monkeypatch, texts):
    """DumpViewportUI answers `texts`; ClickMouse hits a button. Returns the clicked points."""
    clicks = []

    def fake(func, params, project=None):
        if func == "DumpViewportUI":
            return json.dumps({"available": True, "texts": texts})
        assert func == "ClickMouse", func
        clicks.append((float(params["X"]), float(params["Y"])))
        return json.dumps({"ok": True, "clicked": True, "hit": "SButton"})

    monkeypatch.setattr(cli, "_rc_call", fake)
    return clicks


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_each_of_two_same_label_controls_can_be_clicked(monkeypatch, capsys):
    clicks = _stub(monkeypatch, _STEPPERS)
    assert cli.main(["click", ">", "--index", "2"]) == 0
    assert cli.main(["click", ">", "--index", "5"]) == 0
    assert clicks == [(400.0, 200.0), (400.0, 260.0)]


def test_a_duplicated_label_reports_every_match_and_which_one_was_clicked(monkeypatch, capsys):
    clicks = _stub(monkeypatch, _STEPPERS)
    assert cli.main(["click", ">"]) == 0
    body = _out(capsys)
    assert clicks == [(400.0, 200.0)]
    assert body["index"] == 2
    assert [(m["index"], m["y"]) for m in body["matches"]] == [(2, 200), (5, 260)]


def test_a_unique_label_reports_no_match_list(monkeypatch, capsys):
    _stub(monkeypatch, _STEPPERS)
    assert cli.main(["click", "Volume"]) == 0
    assert "matches" not in _out(capsys)


@pytest.mark.parametrize("index", ["1", "99", "-1"])
def test_an_index_that_is_not_a_match_sends_nothing(monkeypatch, capsys, index):
    clicks = _stub(monkeypatch, _STEPPERS)
    assert cli.main(["click", ">", "--index", index]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["clicked"] is False
    assert [m["index"] for m in body["matches"]] == [2, 5]
    assert clicks == []


def test_screen_order_holds_on_a_plugin_whose_dump_has_no_index(monkeypatch, capsys):
    texts = [{"text": ">", "x": 400.0, "y": 260.0}, {"text": ">", "x": 400.0, "y": 200.0}]
    clicks = _stub(monkeypatch, texts)
    assert cli.main(["click", ">"]) == 0
    assert cli.main(["click", ">", "--index", "1"]) == 0
    assert clicks == [(400.0, 200.0), (400.0, 260.0)]


def test_help_click_shows_how_to_pick_one(capsys):
    assert cli.main(["help", "click"]) == 0
    assert "--index" in capsys.readouterr().out.split('uap click "<label>"', 1)[1][:600]
