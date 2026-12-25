"""`uap exec` refuses reading back a render target the script did not create [17tm467jywx]:
exporting the LIV camera's own target asserted RHIReadSurfaceData and killed the shared editor."""

from __future__ import annotations

import json

import pytest

from unreal_agent_player import cli, exec_client
from unreal_agent_player.render_target_guard import render_target_read_refusal

LIB = "unreal.RenderingLibrary"
FMT = "unreal.TextureRenderTargetFormat"
MAKE = f"rt = {LIB}.create_render_target2d(w, 64, 64, {FMT}.RTF_RGBA8)\n"


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _fake(monkeypatch):
    ran = []

    class Fake:
        last_target = None

        def __init__(self, *a, **k):
            pass

        def exec_python(self, code):
            ran.append(code)
            return {"success": True, "result": "None", "output": []}

    monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)
    return ran


FOREIGN = [
    # the crash: a target the script found on a capture component
    f"live = cap.get_editor_property('texture_target')\n{LIB}.export_render_target(w, live, d, 'a.png')",
    f"{LIB}.export_render_target(w, cap.texture_target, d, 'a.png')",
    f"{LIB}.export_render_target(w, unreal.load_asset('/Game/RT'), d, 'a.png')",
    f"c = {LIB}.read_render_target_pixel(w, found, 1, 1)",
    f"{LIB}.read_render_target(w, texture_render_target=found)",
    "def f(rt):\n    " + LIB + ".export_render_target(w, rt, d, 'a.png')",
    MAKE + "rt = cap.get_editor_property('texture_target')\n" + LIB + ".export_render_target(w, rt, d, 'a.png')",
    MAKE.replace("RTF_RGBA8", "RTF_RGBA32F") + LIB + ".export_render_target(w, rt, d, 'a.png')",
    MAKE.replace("RTF_RGBA8", "RTF_RGBA8_SRGB") + LIB + ".export_render_target(w, rt, d, 'a.png')",
    MAKE + "rt.set_editor_property('override_format', x)\n" + LIB + ".export_render_target(w, rt, d, 'a.png')",
    MAKE + f"f = {LIB}.export_render_target\nf(w, other, d, 'a.png')",
    f"getattr({LIB}, 'export_render_target')(w, other, d, 'a.png')",
    f"{LIB}.export_render_target(w, other, d, 'a.png'",     # does not parse
]

OWN = [
    MAKE + f"{LIB}.export_render_target(w, rt, d, 'a.png')",
    f"rt = {LIB}.create_render_target2d(w, 64, 64)\nc = {LIB}.read_render_target_pixel(w, rt, 1, 1)",
    (f"fmt = {FMT}.RTF_RGBA16F if hdr else {FMT}.RTF_RGBA8\n"
     f"self.rt = {LIB}.create_render_target2d(w, 64, 64, format=fmt)\n"
     f"{LIB}.export_render_target(w, self.rt, d, 'a.exr')"),
    "uap_picture(actor, r'C:/a.png')",
    "uap_picture(cap.texture_target, r'C:/a.png')",
    "print('nothing to do with targets')",
]


@pytest.mark.parametrize("code", FOREIGN)
def test_exec_refuses_a_foreign_target(monkeypatch, capsys, code):
    ran = _fake(monkeypatch)
    assert cli.main(["exec", code]) == 1
    err = _out(capsys)["error"]
    assert "uap_picture" in err and "create_render_target2d" in err and "NOT run" in err
    assert not ran


@pytest.mark.parametrize("code", OWN)
def test_exec_allows_own_target_and_helper(monkeypatch, capsys, code):
    ran = _fake(monkeypatch)
    assert cli.main(["exec", code]) == 0, _out(capsys)
    assert ran


def test_exec_file_refuses_too_and_follows_an_execd_file(monkeypatch, capsys, tmp_path):
    ran = _fake(monkeypatch)
    bad = tmp_path / "measure.py"
    bad.write_text(FOREIGN[0] + "\n", encoding="utf-8")
    assert cli.main(["exec-file", str(bad)]) == 1
    assert "NOT run" in _out(capsys)["error"]
    assert cli.main(["exec", f"exec(open(r'{bad}').read(), {{}})"]) == 1
    assert "NOT run" in _out(capsys)["error"]
    assert not ran


def test_helper_is_shipped_only_to_a_script_that_names_it():
    for build in (exec_client.build_isolated_code,
                  lambda c: exec_client.build_client_code(c, "0")):
        with_helper = build("uap_picture(a, r'C:/a.png')")
        assert "def _uap_picture(" in with_helper and '_uap_ns["uap_picture"]' in with_helper
        compile(with_helper, "<wrapped>", "exec")
        without = build("print(1)")
        assert "_uap_picture" not in without and "__UAP_" not in without
        compile(without, "<wrapped>", "exec")


def test_the_shipped_helper_passes_its_own_guard():
    import inspect

    from unreal_agent_player.safe_picture import uap_picture
    assert render_target_read_refusal(inspect.getsource(uap_picture)) is None
