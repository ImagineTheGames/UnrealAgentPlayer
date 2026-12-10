"""`uap log cursor | uap log since -` must work (ClickUp 17tm467cj1c).

`log cursor` prints JSON and `log since` used to take only a bare int, so the AGENTS.md sweep
recipe could not be piped. `log since` now accepts a bare int, the JSON `log cursor` prints, or
`-` for stdin; `log cursor --raw` prints the bare int.
"""

import argparse
import io
import json

import pytest

from unreal_agent_player import cli
from test_log_sweep_truthfulness import _FakeRing, _wire  # noqa: F401  (shared ring model)


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _ring(n=50):
    ring = _FakeRing(capacity=4096)
    for i in range(1, n + 1):
        ring.serialize("Log", "LogTemp", f"line {i}")
    return ring


def _last_json(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_parse_accepts_int_json_and_rejects_junk():
    assert cli._parse_log_cursor("42") == 42
    assert cli._parse_log_cursor('{"ok":true,"cursor":42}') == 42
    assert cli._parse_log_cursor(' {"cursor": 7, "ok": true}\n') == 7
    assert cli._parse_log_cursor("7") == 7
    for bad in ("", "abc", "[1]", '{"ok":true}', '{"cursor":"x"}', '{"cursor":true}', "true"):
        with pytest.raises(argparse.ArgumentTypeError):
            cli._parse_log_cursor(bad)


def test_cursor_output_pipes_into_since(monkeypatch, capsys):
    ring = _ring(50)
    _wire(monkeypatch, ring)
    assert cli.main(["log", "cursor"]) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed.strip().splitlines()[-1])["cursor"] == 50
    for i in range(51, 54):
        ring.serialize("Log", "LogTemp", f"line {i}")
    monkeypatch.setattr("sys.stdin", io.StringIO(printed))
    assert cli.main(["log", "since", "-"]) == 0
    body = _last_json(capsys)
    assert body["count"] == 3


def test_since_accepts_json_positional_and_flag(monkeypatch, capsys):
    ring = _ring(50)
    _wire(monkeypatch, ring)
    for i in range(51, 53):
        ring.serialize("Log", "LogTemp", f"line {i}")
    assert cli.main(["log", "since", '{"ok":true,"cursor":50}']) == 0
    assert _last_json(capsys)["count"] == 2
    assert cli.main(["log", "since", "--since", '{"cursor":50}']) == 0
    assert _last_json(capsys)["count"] == 2


def test_since_bare_int_still_works(monkeypatch, capsys):
    ring = _ring(50)
    _wire(monkeypatch, ring)
    ring.serialize("Log", "LogTemp", "line 51")
    assert cli.main(["log", "since", "50"]) == 0
    assert _last_json(capsys)["count"] == 1
    assert cli.main(["log", "since", "--since", "50"]) == 0
    assert _last_json(capsys)["count"] == 1


def test_cursor_raw_prints_bare_int(monkeypatch, capsys):
    _wire(monkeypatch, _ring(50))
    assert cli.main(["log", "cursor", "--raw"]) == 0
    assert capsys.readouterr().out.strip() == "50"


def test_cursor_without_raw_still_json(monkeypatch, capsys):
    _wire(monkeypatch, _ring(50))
    assert cli.main(["log", "cursor"]) == 0
    assert _last_json(capsys)["cursor"] == 50


def test_bad_cursor_is_an_argparse_error(monkeypatch, capsys):
    _wire(monkeypatch, _ring(5))
    with pytest.raises(SystemExit) as ei:
        cli.main(["log", "since", "notacursor"])
    assert ei.value.code == 2
