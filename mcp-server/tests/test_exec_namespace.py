# ruff: noqa: S102
"""Each `uap exec` / `exec-file` run gets its own globals dict [17tm466r7xu].

Remote exec used to run every script in the one shared console dict, so two scripts crossed each
other's top-level names. Both generated-code paths are exercised here: the client preamble
(editor) and the plain isolation wrapper (-game standalone client)."""

import contextlib
import io
import sys
import types

import pytest

from unreal_agent_player import exec_client as xc


def _console_run(text, g):
    """Run generated text in the shared dict `g`, like the console dict of one process."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(text, "<test>", "exec"), g)
    return "".join(ln + "\n" for ln in buf.getvalue().splitlines() if not ln.startswith("@@UAP_"))


@pytest.fixture
def fake_unreal(monkeypatch):
    mod = types.ModuleType("unreal")
    mod.World = type("World", (), {})
    mod.ObjectIterator = lambda cls: iter([])
    mod.get_editor_subsystem = lambda cls: types.SimpleNamespace(get_game_world=lambda: None)
    mod.UnrealEditorSubsystem = object
    monkeypatch.setitem(sys.modules, "unreal", mod)
    return mod


def _builders(file_path=None):
    return {
        "isolated": lambda code: xc.build_isolated_code(code, file_path),
        "client": lambda code: xc.build_client_code(code, "auto", "", file_path),
    }


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_second_run_does_not_see_first_runs_names(fake_unreal, path):
    build = _builders()[path]
    shared: dict = {}
    _console_run(build("x = 41\ndef helper():\n    return 'a'\nimport json"), shared)
    out = _console_run(build(
        "for n in ('x', 'helper', 'json'):\n"
        "    print(n, n in globals())"), shared)
    assert out.splitlines() == ["x False", "helper False", "json False"]
    with pytest.raises(NameError):
        _console_run(build("print(x)"), shared)


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_two_runs_do_not_overwrite_each_other(fake_unreal, path):
    build = _builders()[path]
    shared: dict = {}
    out_a = _console_run(build("x = 'A'\nprint('a', x)"), shared)
    out_b = _console_run(build("x = 'B'\nprint('b', x)"), shared)
    assert out_a.strip() == "a A" and out_b.strip() == "b B"
    assert "x" not in shared


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_console_globals_gain_no_user_or_uap_names(fake_unreal, path):
    shared: dict = {"keep": 1}
    _console_run(_builders()[path]("y = 2\ndef f():\n    return y"), shared)
    leaked = [k for k in shared if k not in ("keep", "__builtins__")]
    assert leaked == []


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_namespace_is_seeded(fake_unreal, path):
    build = _builders(file_path="C:/x/script_a.txt")[path]
    out = _console_run(build(
        "print(__name__)\nprint(__file__)\nprint(unreal is not None)\n"
        "def f():\n    return __name__\nprint(f())"), {})
    assert out.splitlines() == ["__main__", "C:/x/script_a.txt", "True", "__main__"]


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_inline_code_has_no_file(fake_unreal, path):
    out = _console_run(_builders()[path]("print(__file__)"), {})
    assert out.strip() == "None"


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_function_keeps_its_own_namespace_alive(fake_unreal, path):
    """A callback defined by one run still reads that run's names after the run ends."""
    shared: dict = {}
    _console_run(_builders()[path]("v = 7\ndef cb():\n    return v\nimport builtins\nbuiltins._cb = cb"), shared)
    try:
        assert sys.modules["builtins"]._cb() == 7
    finally:
        del sys.modules["builtins"]._cb


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_py_path_trigger_still_guarded_and_script_runs(fake_unreal, path):
    import re
    text = _builders()[path]("print('a.py ok')")
    assert not re.search(r"\.py", text, re.IGNORECASE)
    assert _console_run(text, {}).strip() == "a.py ok"


def test_client_preamble_world_globals_reach_the_script(fake_unreal):
    out = _console_run(xc.build_client_code("print(UAP_CLIENT, UAP_WORLD)", "auto"), {})
    assert out.strip() == "None None"


# --- --shared-globals and the cross-call hints ------------------------------------------------


def _builders_shared(file_path=None):
    return {
        "isolated": lambda code: xc.build_isolated_code(code, file_path, shared_globals=True),
        "client": lambda code: xc.build_client_code(code, "auto", "", file_path, shared_globals=True),
    }


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_shared_globals_persist_between_runs(fake_unreal, path):
    build = _builders_shared()[path]
    shared: dict = {}
    _console_run(build("AO_TEXTURE_MODE = 'refresh'\ndef run():\n    return 5"), shared)
    out = _console_run(build("print(AO_TEXTURE_MODE, run())"), shared)
    assert out.strip() == "refresh 5"
    assert shared["AO_TEXTURE_MODE"] == "refresh"


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_shared_globals_still_clean_up_uap_names(fake_unreal, path):
    shared: dict = {}
    _console_run(_builders_shared()[path]("y = 2"), shared)
    assert [k for k in shared if k.startswith("_uap_") or k in ("UAP_WORLD", "UAP_CLIENT")] == []


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_nameerror_names_shared_dict_and_flag(fake_unreal, path):
    build = _builders()[path]
    shared: dict = {"run": lambda: 1}  # defined by an earlier --shared-globals run
    with pytest.raises(NameError) as ei:
        _console_run(build("run()"), shared)
    msg = str(ei.value)
    assert "'run'" in msg and "--shared-globals" in msg


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_nameerror_for_unknown_name_is_untouched(fake_unreal, path):
    with pytest.raises(NameError) as ei:
        _console_run(_builders()[path]("nothing_here()"), {"other": 1})
    assert "--shared-globals" not in str(ei.value)


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_silent_globals_get_read_warns(fake_unreal, path):
    build = _builders()[path]
    shared: dict = {"AO_TEXTURE_MODE": "refresh"}
    out = _console_run(build(
        "mode = globals().get('AO_TEXTURE_MODE', 'init')\nprint('mode', mode)"), shared)
    assert "mode init" in out
    assert "WARNING uap exec" in out and "'AO_TEXTURE_MODE'" in out and "--shared-globals" in out


@pytest.mark.parametrize("code", [
    "globals().pop('HS_SAVE', False)",
    "x = 'HS_SAVE' in globals()",
    "x = globals()['HS_SAVE']",
])
def test_scan_detects_global_reads(code):
    assert xc.scan_shared_reads(code, {"HS_SAVE": True}) == ["HS_SAVE"]


def test_scan_ignores_absent_names_and_bad_code():
    assert xc.scan_shared_reads("globals().get('HS_SAVE')", {}) == []
    assert xc.scan_shared_reads("def (", {"HS_SAVE": 1}) == []
    assert xc.scan_shared_reads("globals().get(name)", {"name": 1}) == []


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_no_warning_when_name_not_in_shared(fake_unreal, path):
    out = _console_run(_builders()[path]("print(globals().get('AO_TEXTURE_MODE', 'init'))"), {})
    assert out.strip() == "init"


def test_cli_exposes_shared_globals_flag():
    from unreal_agent_player import cli
    p = cli.build_parser() if hasattr(cli, "build_parser") else None
    if p is None:
        pytest.skip("no build_parser")
    assert p.parse_args(["exec", "1", "--shared-globals"]).shared_globals is True
    assert p.parse_args(["exec-file", "x.txt", "--shared-globals"]).shared_globals is True
    assert p.parse_args(["exec", "1"]).shared_globals is False


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_unreal_wrappers_dropped_even_when_namespace_is_a_cycle(fake_unreal, path):
    """A script that defines a function (ns -> func -> ns cycle) must not leave its unreal
    wrappers alive after the run: they are freed by refcount, not by the later cyclic collect
    UE runs before every GC [17tm467hjjq]. Plain data and callables the script made stay."""
    import gc
    import weakref

    wrapper_cls = type("Actor", (), {"__module__": "unreal"})
    fake_unreal.Actor = wrapper_cls
    refs: list = []

    def make():
        a = wrapper_cls()
        refs.append(weakref.ref(a))
        return a

    fake_unreal.make_actor = make
    build = _builders()[path]
    shared: dict = {}
    gc.disable()
    try:
        _console_run(build(
            "import unreal\n"
            "actor = unreal.make_actor()\n"
            "keep = 5\n"
            "def helper():\n    return actor\n"), shared)
        assert refs and refs[0]() is None
    finally:
        gc.enable()


@pytest.mark.parametrize("path", ["isolated", "client"])
def test_unreal_wrappers_in_containers_dropped_and_cycle_reaped(fake_unreal, path):
    """A wrapper cached in a dict/list (xr_reach keeps `_FA_CACHE = {name: (actor, [])}`) must die
    at the end of the run too, and the run's cyclic garbage is collected in the same call, so
    nothing is left for the full cyclic collect UE runs before the next engine GC [17tm467hjjq]."""
    import gc
    import weakref

    wrapper_cls = type("Actor", (), {"__module__": "unreal"})
    fake_unreal.Actor = wrapper_cls
    refs: list = []

    def make():
        a = wrapper_cls()
        refs.append(weakref.ref(a))
        return a

    fake_unreal.make_actor = make
    build = _builders()[path]
    shared: dict = {}
    gc.disable()
    try:
        _console_run(build(
            "import unreal\n"
            "cache = {}\n"
            "cache['a'] = (unreal.make_actor(), [])\n"
            "pool = [unreal.make_actor()]\n"
            "plain = {'n': 1}\n"
            "def helper():\n    return cache\n"), shared)
        assert len(refs) == 2 and all(r() is None for r in refs)
    finally:
        gc.enable()
