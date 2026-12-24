"""`uap log verbose` (ClickUp 17tm466g07n): one category in, one plugin call out."""
import json

from unreal_agent_player import cli


def _run(monkeypatch, capsys, argv, reply):
    calls = []

    def fake(obj, func, params, project, needs=""):
        calls.append((obj, func, params))
        return dict(reply)

    monkeypatch.setattr(cli, "_rc_object_json", fake)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    args = cli.build_parser().parse_args(argv)
    code = args.func(args)
    return code, calls, json.loads(capsys.readouterr().out)


def test_verbose_enables_one_category(monkeypatch, capsys):
    code, calls, body = _run(monkeypatch, capsys, ["log", "verbose", "LogIrisRpc"],
                             {"ok": True, "category": "LogIrisRpc", "verbosity": "Verbose"})
    assert code == 0
    assert calls == [(cli._LOG_CAPTURE_OBJ, "SetVerboseCapture",
                      {"Category": "LogIrisRpc", "bEnable": True, "bVeryVerbose": False})]
    assert "--verbosity Verbose --category LogIrisRpc" in body["next"]


def test_off_disables(monkeypatch, capsys):
    _, calls, body = _run(monkeypatch, capsys, ["log", "verbose", "LogIrisRpc", "--off"], {"ok": True})
    assert calls[0][2]["bEnable"] is False
    assert "next" not in body


def test_refusal_exits_nonzero(monkeypatch, capsys):
    code, _, body = _run(monkeypatch, capsys, ["log", "verbose", "Nope"],
                         {"ok": False, "error": "no registered log category named 'Nope'"})
    assert code == 1
    assert body["ok"] is False
