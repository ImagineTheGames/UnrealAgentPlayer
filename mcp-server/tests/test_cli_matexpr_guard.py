"""`uap exec` refuses the material-expression delete that crashed the shared editor [17tm466fyvr]."""

import asyncio
import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.matexpr_guard import delete_expression_refusal
from unreal_agent_player.tools.python_exec import exec_python

CALL = "unreal.MaterialEditingLibrary.delete_material_expression(m, e)"


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.fixture
def ran(monkeypatch):
    """Every script that reached the editor."""
    seen = []

    class Fake:
        last_target = None

        def __init__(self, *a, **k):
            pass

        def exec_python(self, code):
            seen.append(code)
            return {"success": True, "result": "None", "output": []}

    monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)
    return seen


@pytest.mark.parametrize("code", [
    "import unreal\n" + CALL,
    "mel = unreal.MaterialEditingLibrary\nf = mel.delete_material_expression\nf(m, e)",
    "getattr(mel, 'delete_material_expression')(m, e)",
    "mel.delete_material_expression_in_function(fn, e)",
    "lib.call_method('DeleteMaterialExpression', (m, e))",
])
def test_exec_refuses_the_delete(ran, capsys, code):
    assert cli.main(["exec", code]) == 1
    assert not ran
    err = _out(capsys)["error"]
    assert "17tm466fyvr" in err and "unconnected" in err and "NOT run" in err


def test_no_override_flag_lets_it_through(ran, capsys):
    assert cli.main(["exec", CALL, "--unsafe-level-load", "--allow-pie-writes",
                     "--allow-pie-transition"]) == 1
    assert not ran


def test_exec_file_refuses_it(ran, capsys, tmp_path):
    script = tmp_path / "rebuild.py"
    script.write_text("import unreal\n" + CALL + "\n", encoding="utf-8")
    assert cli.main(["exec-file", str(script)]) == 1
    assert not ran
    assert "17tm466fyvr" in _out(capsys)["error"]


def test_exec_file_refuses_it_inside_an_imported_helper(ran, capsys, tmp_path):
    (tmp_path / "mat_helper_fyvr.py").write_text(
        "def clear(m, e):\n    " + CALL + "\n", encoding="utf-8")
    script = tmp_path / "rebuild.py"
    script.write_text("import mat_helper_fyvr\nmat_helper_fyvr.clear(1, 2)\n", encoding="utf-8")
    assert cli.main(["exec-file", str(script)]) == 1
    assert not ran


@pytest.mark.parametrize("code", [
    "# never delete_material_expression(m, e) from Python\nprint(1)",
    '"""Never calls mel.delete_material_expression()."""\nprint(1)',
    "unreal.MaterialEditingLibrary.delete_all_material_expressions(m)",
])
def test_warnings_in_text_and_delete_all_still_run(ran, capsys, code):
    assert cli.main(["exec", code]) == 0
    assert ran


def test_unparsable_joined_includes_still_catch_the_call():
    assert delete_expression_refusal("print(1)", "x = 1\n  from __future__ import (\n" + CALL)


def test_mcp_exec_python_refuses_it():
    class NoEditor:
        def exec_python(self, code):
            raise AssertionError("reached the editor")

    body = asyncio.run(exec_python(rc=None, py_exec=NoEditor(), code=CALL))
    assert body["ok"] is False and "17tm466fyvr" in json.dumps(body)
