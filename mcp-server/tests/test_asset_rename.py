"""`uap asset rename` reads state back; raw exec rename is refused [17tm466g81p]."""

import json
from argparse import Namespace
from typing import ClassVar

import pytest

from unreal_agent_player import asset_rename as ar
from unreal_agent_player import cli


def _info(**kw):
    base = {"old": "/Game/A", "new": "/Game/B", "old_existed": True, "new_existed": False,
            "call_result": True, "old_exists": False, "new_exists": True}
    base.update(kw)
    return base


def test_success():
    b = ar.rename_body(_info())
    assert b["ok"] and b["renamed"]


def test_cancelled_modal_is_not_ok():
    # rename_asset False, state unchanged: the exact CDO-modal no-op
    b = ar.rename_body(_info(call_result=False, old_exists=True, new_exists=False))
    assert not b["ok"] and not b["renamed"] and "did NOT happen" in b["error"]


def test_call_true_but_state_unchanged_is_not_ok():
    assert not ar.rename_body(_info(old_exists=True, new_exists=False))["ok"]


def test_missing_source_target_exists_exception_noreport():
    assert "does not exist" in ar.rename_body(_info(old_existed=False))["error"]
    assert "already exists" in ar.rename_body(_info(new_existed=True))["error"]
    assert "raised" in ar.rename_body({"exception": "boom"})["error"]
    assert not ar.rename_body(None)["ok"]


def test_parse_marker():
    line = ar.MARKER + json.dumps(_info())
    assert ar.parse_marker(["noise", line])["new"] == "/Game/B"
    assert ar.parse_marker(["nothing"]) is None
    assert ar.parse_marker([ar.MARKER + "{bad"]) is None


def test_built_code_compiles():
    compile(ar.build_rename_code("/Game/A", "/Game/B"), "<r>", "exec")


@pytest.mark.parametrize("code", [
    "unreal.AssetToolsHelpers.get_asset_tools().rename_assets([d])",
    "x.rename_asset( a, b)",
    "d = unreal.AssetRenameData(a, b, c)",
])
def test_exec_rename_refused(code, monkeypatch):
    monkeypatch.delenv(ar.EXEC_RENAME_OVERRIDE_ENV, raising=False)
    assert "uap asset rename" in ar.exec_rename_refusal(code)


def test_exec_rename_override_and_unrelated(monkeypatch):
    monkeypatch.delenv(ar.EXEC_RENAME_OVERRIDE_ENV, raising=False)
    assert ar.exec_rename_refusal("print('rename_assets is a word')") is None
    monkeypatch.setenv(ar.EXEC_RENAME_OVERRIDE_ENV, "1")
    assert ar.exec_rename_refusal("x.rename_assets([])") is None


class _Fake:
    out: ClassVar[list] = []

    def __init__(self, *a, **k):
        pass

    def exec_python(self, code):
        return {"success": True, "result": "None", "output": [{"output": o} for o in _Fake.out]}


def _args():
    return Namespace(old="/Game/A", new="/Game/B", project=None, agent=None)


def test_verb_reports_false_on_noop(monkeypatch):
    monkeypatch.setattr(cli, "PythonRemoteExecClient", _Fake)
    _Fake.out = [ar.MARKER + json.dumps(_info(call_result=False, old_exists=True, new_exists=False))]
    assert cli._asset_rename_body(_args())["ok"] is False


def test_verb_reports_true_on_move(monkeypatch):
    monkeypatch.setattr(cli, "PythonRemoteExecClient", _Fake)
    _Fake.out = [ar.MARKER + json.dumps(_info())]
    assert cli._asset_rename_body(_args())["ok"] is True


def test_verb_rejects_non_path():
    a = _args()
    a.old = "A"
    with pytest.raises(cli.AgentError):
        cli._asset_rename_body(a)


def test_parser_has_asset_rename():
    p = cli.build_parser() if hasattr(cli, "build_parser") else None
    if p is not None:
        ns = p.parse_args(["asset", "rename", "/Game/A", "/Game/B"])
        assert ns.func is cli._asset
