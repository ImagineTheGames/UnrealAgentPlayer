from unreal_agent_player.cli import _pie, _report_diag, _screenshot_body, build_parser
from unreal_agent_player.reporting.session import ReportSession


def test_report_diag_routes_with_project():
    args = build_parser().parse_args(["report", "diag", "--project", "Foo"])
    assert args.func is _report_diag
    assert args.project == "Foo"


def test_parse_perf_extracts_frame_timing_and_fps():
    from unreal_agent_player.cli import _parse_perf
    p = _parse_perf("Frame: 11.20 ms\nGame: 5.10 ms\nDraw: 3.40 ms\nGPU: 8.90 ms", "FPS: 60.0")
    assert p["frame_ms"] == 11.2
    assert p["game_ms"] == 5.1
    assert p["draw_ms"] == 3.4
    assert p["gpu_ms"] == 8.9
    assert p["fps"] == 60.0


def test_parse_perf_handles_empty():
    from unreal_agent_player.cli import _parse_perf
    assert _parse_perf("", "") == {}


# --- #2: `uap pie` verbs route correctly (no editor needed for arg wiring) ---

def test_pie_wait_parses_seconds_and_routes_to_pie():
    args = build_parser().parse_args(["pie", "wait", "5"])
    assert args.func is _pie
    assert args.pie_cmd == "wait"
    assert args.seconds == 5.0


def test_pie_start_and_stop_route_to_pie():
    for verb in ("start", "stop"):
        args = build_parser().parse_args(["pie", verb])
        assert args.func is _pie
        assert args.pie_cmd == verb


def test_find_clickable_prefers_exact_then_substring():
    from unreal_agent_player.cli import _find_clickable
    els = [
        {"text": "VR TRAINING", "x": 100, "y": 50},
        {"text": "Settings", "x": 100, "y": 90},
        {"text": "Start VR Match", "x": 100, "y": 130},
    ]
    # exact (case-insensitive) wins even though "vr" also appears elsewhere
    assert _find_clickable(els, "vr training")[0]["x"] == 100
    assert _find_clickable(els, "vr training")[0]["y"] == 50
    # substring fallback
    assert _find_clickable(els, "Settings")[0]["y"] == 90
    assert _find_clickable(els, "Match")[0]["text"] == "Start VR Match"
    # no match
    assert _find_clickable(els, "Quit") == []


def test_click_routes_with_label_and_project():
    from unreal_agent_player.cli import _click
    a = build_parser().parse_args(["click", "VR TRAINING", "--project", "PBW"])
    assert a.func is _click
    assert a.label == "VR TRAINING"
    assert a.project == "PBW"


def test_tab_and_nav_route():
    from unreal_agent_player.cli import _nav, _tab
    t = build_parser().parse_args(["tab", "VRTraining", "--project", "PBW"])
    assert t.func is _tab and t.tab_id == "VRTraining" and t.project == "PBW"
    n = build_parser().parse_args(["nav", "down"])
    assert n.func is _nav and n.direction == "down"
    # invalid direction is rejected
    import pytest as _pt
    with _pt.raises(SystemExit):
        build_parser().parse_args(["nav", "sideways"])


def test_help_catalog_has_recipes(capsys):
    from unreal_agent_player.cli import _help
    assert build_parser().parse_args(["help"]).func is _help
    assert build_parser().parse_args(["tools"]).func is _help
    # `uap help` is now a short index; the full catalog moved to `uap help --all` (and the
    # mouse section to `uap help mouse`). Both must still be reachable from the index.
    assert _help(None) == 0
    index = capsys.readouterr().out
    assert "read-ui" in index
    assert "report finish" in index
    assert "docs/agent-testing.md" in index
    assert "help --all" in index
    assert _help(build_parser().parse_args(["help", "--all"])) == 0
    out = capsys.readouterr().out
    # The catalog must teach the click chain (read-ui coords -> inject mouse) -- the implicit
    # chain that agents had to reverse-engineer.
    assert "read-ui" in out
    assert "InjectMouseMove" in out
    assert "report finish" in out
    assert "docs/agent-testing.md" in out
    assert _help(build_parser().parse_args(["help", "mouse"])) == 0
    assert "InjectMouseMove" in capsys.readouterr().out


# --- #3: report finish must not pass without required visual proof ---

def test_screenshot_required_by_default(tmp_path):
    # No requires_screenshot arg -> default True -> a pass with no screenshot auto-fails.
    s = ReportSession(task="t", run_dir=tmp_path, quote="q")
    assert s.requires_screenshot is True
    s.finish("pass", "done")
    assert s.status == "fail"


def test_report_start_default_requires_screenshot_with_optout():
    from unreal_agent_player.cli import build_parser
    assert build_parser().parse_args(["report", "start", "q"]).require_screenshot is True
    a = build_parser().parse_args(["report", "start", "q", "--no-require-screenshot"])
    assert a.require_screenshot is False


def test_gate_downgrades_pass_when_required_and_no_screenshot(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", requires_screenshot=True)
    s.finish("pass", "done")
    assert s.status == "fail"


def test_gate_keeps_pass_when_required_and_screenshot_present(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", requires_screenshot=True)
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n")
    s.add_screenshot(str(tmp_path / "x.png"), "cap")
    s.finish("pass", "done")
    assert s.status == "pass"


def _png(p):
    p.write_bytes(b"\x89PNG\r\n")
    return str(p)


def test_pass_allowed_when_screenshot_from_editor_under_test(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", project="ProjectBrokenWings",
                      requires_screenshot=True)
    s.add_screenshot(_png(tmp_path / "x.png"), "cap", provenance="ProjectBrokenWings")
    s.finish("pass", "done")
    assert s.status == "pass"


def test_pass_fails_when_screenshot_is_of_another_editor(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", project="ProjectBrokenWings",
                      requires_screenshot=True)
    s.add_screenshot(_png(tmp_path / "x.png"), "cap", provenance="SchoolsOut")  # wrong editor
    s.finish("pass", "done")
    assert s.status == "fail"


def test_pass_fails_when_screenshot_has_no_provenance(tmp_path):
    # real shot but unknown origin (manual attach) + the report has a project -> not proof.
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", project="ProjectBrokenWings",
                      requires_screenshot=True)
    s.add_screenshot(_png(tmp_path / "x.png"), "cap")  # provenance=None
    s.finish("pass", "done")
    assert s.status == "fail"


def test_provenance_matches_with_project_suffix(tmp_path):
    # report project 'SchoolsOutVR' vs shot provenance 'SchoolsOut' -> substring match OK.
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", project="SchoolsOutVR",
                      requires_screenshot=True)
    s.add_screenshot(_png(tmp_path / "x.png"), "cap", provenance="SchoolsOut")
    s.finish("pass", "done")
    assert s.status == "pass"


def test_gate_no_downgrade_when_not_required(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", requires_screenshot=False)
    s.finish("pass", "done")
    assert s.status == "pass"


def test_gate_does_not_touch_fail_verdict(tmp_path):
    s = ReportSession(task="t", run_dir=tmp_path, quote="q", requires_screenshot=True)
    s.finish("fail", "broken")
    assert s.status == "fail"


def test_requires_screenshot_roundtrips_through_load(tmp_path):
    ReportSession(task="t", run_dir=tmp_path, quote="q", requires_screenshot=True)
    loaded = ReportSession.load(tmp_path)
    assert loaded.requires_screenshot is True


# --- #4: screenshot reports failure (not a silent ok) when no file lands ---

def test_screenshot_body_ok_when_file_exists():
    b = _screenshot_body("shot.png", True)
    assert b["ok"] is True
    assert b["exists"] is True
    assert b["path"] == "shot.png"


def test_screenshot_body_fails_with_reason_when_missing():
    b = _screenshot_body("shot.png", False)
    assert b["ok"] is False
    assert b["exists"] is False
    assert "PIE" in b["error"]


def test_report_screenshot_disk_attach_warns_no_provenance(monkeypatch, capsys, tmp_path):
    import json
    from types import SimpleNamespace

    from unreal_agent_player import cli

    class FakeSession:
        def add_screenshot(self, path, caption, keep_png=False):
            return "shots/0.jpg"

    monkeypatch.setattr(cli, "_require_active", lambda agent=None: FakeSession())
    args = SimpleNamespace(source=None, file=str(tmp_path / "a.jpg"), caption="", png=False,
                           agent=None)
    assert cli._report_screenshot(args) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] is True
    assert "will NOT count as pass proof" in body["warning_provenance"]
    assert "uap screenshot" in body["warning_provenance"]
