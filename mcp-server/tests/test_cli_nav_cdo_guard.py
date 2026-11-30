"""`uap exec` refuses ANY NavigationSystemV1 static while PIE is live (CDO ensure), and the
no-world spelling always."""

import json
from typing import ClassVar

import pytest

from unreal_agent_player import cli


class _Fake:
    ran: ClassVar[list] = []

    def __init__(self, *a, **k):
        pass

    def exec_python(self, code):
        _Fake.ran.append(code)
        return {"success": True, "result": "None", "output": []}


_PIE = {"live": True}


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    _Fake.ran = []
    _PIE["live"] = True
    monkeypatch.setattr(cli, "PythonRemoteExecClient", _Fake)
    monkeypatch.setattr(cli, "_exec_client_is_noop", lambda *a, **k: True)
    monkeypatch.setattr(cli, "_rc_call", lambda func, params, project=None, **k: _PIE["live"])


NOWORLD = [
    "unreal.NavigationSystemV1.find_path_to_location_synchronously()",
    "unreal.NavigationSystemV1.find_path_to_location_synchronously(None, a, b)",
    "unreal.NavigationSystemV1.project_point_to_navigation(, p)",
    "NavigationSystemV1.get_navigation_system( )",
]
WITH_WORLD = [
    "unreal.NavigationSystemV1.find_path_to_location_synchronously(w, a, b)",
    "unreal.NavigationSystemV1.project_point_to_navigation(pie_world, p)",
    "unreal.NavigationSystemV1.get_navigation_system(world)",
    "unreal.NavigationSystemV1.is_navigation_being_built(w)",
]
UNRELATED = [
    "unreal.SONavDevLibrary.find_nav_path(w, a, b)",
    "nav.find_path_to_location_synchronously(w, a, b)",
    "print('NavigationSystemV1 is a class')",
]


@pytest.mark.parametrize("code", NOWORLD)
def test_noworld_refused_even_without_pie(code):
    _PIE["live"] = False
    assert cli._exec_nav_cdo_refusal(code)


@pytest.mark.parametrize("code", WITH_WORLD)
def test_world_arg_still_refused_while_pie_live(code):
    msg = cli._exec_nav_cdo_refusal(code)
    assert msg and "SONavDevLibrary" in msg


@pytest.mark.parametrize("code", WITH_WORLD)
def test_world_arg_allowed_when_no_pie(code):
    _PIE["live"] = False
    assert cli._exec_nav_cdo_refusal(code) is None


@pytest.mark.parametrize("code", UNRELATED)
def test_unrelated_passes(code):
    assert cli._exec_nav_cdo_refusal(code) is None


def test_editor_unreachable_allows(monkeypatch):
    def boom(*a, **k):
        raise cli.AgentError(next(iter(cli.ErrorCode)), "down")
    monkeypatch.setattr(cli, "_rc_call", boom)
    assert cli._exec_nav_cdo_refusal(WITH_WORLD[0]) is None


def test_exec_refuses_and_does_not_run(capsys):
    assert cli.main(["exec", WITH_WORLD[0]]) == 1
    assert _Fake.ran == []
    assert "SONavDevLibrary" in json.loads(capsys.readouterr().out)["error"]


ALIAS = [
    "n = unreal.NavigationSystemV1\nr = n.find_path_to_location_synchronously(w, a, b)",
    "n=unreal.NavigationSystemV1\nn.project_point_to_navigation(w, p)",
    "f = getattr(unreal.NavigationSystemV1, 'find_path_to_location_synchronously')",
    "f = unreal.NavigationSystemV1.find_path_to_location_synchronously\nf(w, a, b)",
]


@pytest.mark.parametrize("code", ALIAS)
def test_alias_refused_while_pie_live(code):
    msg = cli._exec_nav_cdo_refusal(code)
    assert msg and "SONavDevLibrary" in msg


@pytest.mark.parametrize("code", ALIAS)
def test_alias_allowed_when_no_pie(code):
    _PIE["live"] = False
    assert cli._exec_nav_cdo_refusal(code) is None


def test_isinstance_not_refused():
    assert cli._exec_nav_cdo_refusal("isinstance(x, unreal.NavigationSystemV1)") is None


MATPROP_LOOPS = [
    "for p in unreal.MaterialProperty:\n    unreal.MaterialEditingLibrary.get_material_property_input_node(m, p)",
    "[unreal.MaterialEditingLibrary.get_material_property_input_node(m, p) for p in list(unreal.MaterialProperty)]",
    "for n in dir(unreal.MaterialProperty):\n    get_material_property_input_node(m, getattr(unreal.MaterialProperty, n))",
]


@pytest.mark.parametrize("code", MATPROP_LOOPS)
def test_matprop_loop_refused(code):
    msg = cli._exec_matprop_loop_refusal(code)
    assert msg and "MaterialProperty" in msg


def test_matprop_single_call_allowed():
    code = "unreal.MaterialEditingLibrary.get_material_property_input_node(m, unreal.MaterialProperty.MP_BASE_COLOR)"
    assert cli._exec_matprop_loop_refusal(code) is None
    assert cli._exec_matprop_loop_refusal("for p in props: print(p)") is None


def test_exec_refuses_matprop_loop_and_does_not_run(capsys):
    assert cli.main(["exec", MATPROP_LOOPS[0]]) == 1
    assert _Fake.ran == []


MORE_FNS = [
    "unreal.NavigationSystemV1.is_navigation_being_built(world)",
    "unreal.NavigationSystemV1.get_navigation_system(world)",
    "unreal.NavigationSystemV1.get_current(world)",
    "from unreal import NavigationSystemV1 as N\nN.is_navigation_being_built(w)",
    "print(unreal.NavigationSystemV1.is_navigation_being_built)",
]


@pytest.mark.parametrize("code", MORE_FNS)
def test_more_fns_refused_while_pie_live(code):
    msg = cli._exec_nav_cdo_refusal(code)
    assert msg and "SONavDevLibrary" in msg and "editor-python-traps.md" in msg


def test_static_class_allowed():
    assert cli._exec_nav_cdo_refusal("unreal.NavigationSystemV1.static_class()") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("code", MORE_FNS)
async def test_mcp_exec_python_refuses_nav_static(code):
    from unreal_agent_player.tools.python_exec import exec_python

    class Py:
        def exec_python(self, code, unattended=True):
            raise AssertionError("must not run")

    res = await exec_python(rc=None, py_exec=Py(), code=code)
    assert res["ok"] is False and "SONavDevLibrary" in str(res)
