# ruff: noqa: S102
"""The two script-side editor killers of 2026-12: the bound-method type with no weakref slot that
Python's collector reads past [17tm467hjjq], and library calls that dereference None [17tm467hj66]."""

import contextlib
import ctypes
import gc
import io
import json
import struct
import sys
import types

import pytest

from unreal_agent_player import exec_client as xc
from unreal_agent_player import transport
from unreal_agent_player.py_type_fix import GC_SLOT_FIX_SRC

BROKEN = "builtin_function_or_method_with_closure"
_IMMORTAL: list = []          # a type whose layout was edited is never handed back to the allocator


def _slot(t):
    return ctypes.c_ssize_t.from_address(id(t) + 0xD0)


def _type(name, broken):
    t = type(name, (), {"__slots__": ("a",)})
    assert t.__weakrefoffset__ == 0
    if broken:
        _slot(t).value = t.__basicsize__      # the engine bug: the slot starts where the object ends
    _IMMORTAL.append(t)
    return t


def _fix():
    ns: dict = {}
    exec(GC_SLOT_FIX_SRC, ns)
    return ns["_uap_gc_slot_fix"]


pytestmark = pytest.mark.skipif(struct.calcsize("P") != 8, reason="64-bit layout only")


def test_the_broken_type_loses_its_weakref_slot_and_a_second_run_is_a_no_op():
    t = _type(BROKEN, broken=True)
    assert t.__weakrefoffset__ + 8 > t.__basicsize__        # precondition: really broken
    assert _fix()(t) == "fixed"
    assert t.__weakrefoffset__ == 0
    assert _fix()(t) == "not needed"
    obj = t()
    obj.a = [obj]                                           # a cycle, the shape that crashed
    del obj
    gc.collect()


def test_a_type_whose_slot_is_inside_the_object_is_left_alone():
    if sys.version_info < (3, 12):
        t = type(BROKEN, (), {"__slots__": ("a", "__weakref__")})
    else:
        # 3.12 puts a declared __weakref__ in front of the object (negative offset), so place
        # one inside by hand, over the last member. No instance is ever made of this type.
        t = type(BROKEN, (), {"__slots__": ("a", "b")})
        _slot(t).value = t.__basicsize__ - 8
        _IMMORTAL.append(t)
    before = t.__weakrefoffset__
    assert 0 < before <= t.__basicsize__ - 8                # precondition: really inside
    assert _fix()(t) == "not needed"
    assert t.__weakrefoffset__ == before
    if sys.version_info >= (3, 12):
        _slot(t).value = 0


@pytest.mark.skipif(sys.version_info < (3, 12), reason="managed weakref slots start in 3.12")
def test_a_type_with_a_managed_weakref_slot_is_left_alone():
    t = type(BROKEN, (), {"__slots__": ("a", "__weakref__")})
    before = t.__weakrefoffset__
    assert before < 0                                       # precondition: really managed
    assert _fix()(t) == "not needed"
    assert t.__weakrefoffset__ == before


def test_another_type_is_never_written():
    t = _type("something_else", broken=True)
    before = t.__weakrefoffset__
    assert _fix()(t).startswith("skipped: unexpected type")
    assert t.__weakrefoffset__ == before
    _slot(t).value = 0


def test_without_unreal_it_reports_and_does_not_raise(monkeypatch):
    monkeypatch.setitem(sys.modules, "unreal", None)
    assert _fix()().startswith("failed: ")


def test_every_identity_probe_runs_the_fix_and_reports_it(monkeypatch):
    t = _type(BROKEN, broken=True)
    mod = types.ModuleType("unreal")
    mod.UnrealEditorSubsystem = object
    mod.get_editor_subsystem = lambda cls: object()
    mod.Paths = types.SimpleNamespace(get_project_file_path=lambda: "E:/P/SchoolsOut.uproject")
    engine_version = t()
    mod.SystemLibrary = types.SimpleNamespace(get_engine_version=engine_version,
                                              get_command_line=lambda: "")
    monkeypatch.setitem(sys.modules, "unreal", mod)
    client = transport.PythonRemoteExecClient
    out = json.loads(eval(client.quiet_expr(client.NODE_PROBE_BODY), {}))
    assert out["gc_fix"] == "fixed" and out["project"].endswith("SchoolsOut.uproject")
    assert t.__weakrefoffset__ == 0


def test_a_node_cached_by_an_older_uap_is_probed_again(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.delenv("UAP_NODE_CACHE", raising=False)
    monkeypatch.setattr(transport, "_pid_alive", lambda pid: True)
    client = transport.PythonRemoteExecClient(node_project_substr="SchoolsOut")
    old = {"node": "n1", "project": "E:/P/SchoolsOut.uproject", "role": "editor", "pid": 7}
    client._remember_node(old)
    client._cache_file().write_text(json.dumps(old), encoding="utf-8")   # what an older uap wrote
    assert client._cached_node() is None
    client._remember_node({**old, "gc_fix": "fixed"})
    assert client._cached_node()["node"] == "n1"


# --- None arguments the engine does not check -----------------------------------------------------

@pytest.fixture
def lib(monkeypatch):
    calls: list = []
    mod = types.ModuleType("unreal")
    mod.World = type("World", (), {})
    mod.ObjectIterator = lambda cls: iter([])
    mod.get_editor_subsystem = lambda cls: types.SimpleNamespace(get_game_world=lambda: None)
    mod.UnrealEditorSubsystem = object
    mod.MaterialEditingLibrary = types.SimpleNamespace(
        get_material_expression_input_names=lambda e: calls.append(("names", e)) or ["A"])
    mod.Exporter = types.SimpleNamespace(
        run_asset_export_task=lambda task: calls.append(("export", task)) or True)
    mod.Task = lambda obj: types.SimpleNamespace(get_editor_property=lambda n: obj)
    mod.calls = calls
    monkeypatch.setitem(sys.modules, "unreal", mod)
    return mod


def _run(path, code):
    text = (xc.build_isolated_code(code) if path == "isolated" else xc.build_client_code(code, "auto"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(text, "<test>", "exec"), {})
    return "".join(ln for ln in buf.getvalue().splitlines(True) if not ln.startswith("@@UAP_"))


BAD = [
    "import unreal\nM = unreal.MaterialEditingLibrary\nx = None\nM.get_material_expression_input_names(x)",
    "import unreal\nunreal.Exporter.run_asset_export_task(unreal.Task(None))",
    "import unreal\ndef f(t):\n    return unreal.Exporter.run_asset_export_task(task=t)\nf(None)",
]


@pytest.mark.parametrize("path", ["isolated", "client"])
@pytest.mark.parametrize("code", BAD)
def test_a_none_argument_raises_and_never_reaches_the_engine(lib, path, code):
    with pytest.raises(ValueError, match="would crash the shared editor"):
        _run(path, code)
    assert lib.calls == []


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_good_calls_pass_through_unchanged(lib, path):
    out = _run(path, "import unreal\n"
                     "print(unreal.MaterialEditingLibrary.get_material_expression_input_names('expr'))\n"
                     "print(unreal.Exporter.run_asset_export_task(unreal.Task('asset')))")
    assert out.splitlines() == ["['A']", "True"]
    assert [c[0] for c in lib.calls] == ["names", "export"]


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_traceback_line_and_syntax_error_are_the_scripts_own(lib, path):
    with pytest.raises(ZeroDivisionError) as err:
        _run(path, "# get_material_expression_input_names\n\n1/0")
    assert err.traceback[-1].lineno == 2          # pytest counts from 0: line 3 of the script
    with pytest.raises(SyntaxError):
        _run(path, "run_asset_export_task(")
