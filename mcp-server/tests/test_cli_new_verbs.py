"""CLI cover for the verbs added to close the 2026-08-27 verification-session gaps:
sustained input, frame-rate sampling, log reading, helper listing, VR-preview PIE, and
--agent being accepted everywhere.
"""

import json

import pytest

from unreal_agent_player import cli
from unreal_agent_player.errors import AgentError, ErrorCode


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    # No exec-based port resolution in tests.
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _stub_rc(monkeypatch, table):
    """Route _rc_call through a {func: value-or-callable} table and record the calls."""
    seen = []

    def fake(func, params, project=None):
        seen.append((func, params, project))
        if func not in table:
            raise AssertionError(f"unexpected RC call {func}")
        val = table[func]
        return val(params) if callable(val) else val

    monkeypatch.setattr(cli, "_rc_call", fake)
    return seen


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


# --- P3: ListTestHelpers must come back with names -------------------------------------

_HELPERS_JSON = json.dumps({"helpers": [
    {"name": "USchoolsOutTestHelpers::GetJanitorState", "category": "Janitor",
     "tooltip": "", "phase": "Playing",
     "arg_schema": {"type": "object", "properties": {}},
     "return_schema": {"type": "string"}, "supported": True, "unsupported_reason": ""},
    {"name": "USchoolsOutTestHelpers::GetPlayerSpeed", "category": "Player",
     "tooltip": "", "phase": "Playing", "arg_schema": None,
     "return_schema": None, "supported": True, "unsupported_reason": ""},
]})


def test_helpers_verb_returns_names_not_empty_objects(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"ListTestHelpersJson": _HELPERS_JSON})
    assert cli.main(["helpers", "--names"]) == 0
    body = _out(capsys)
    assert body["count"] == 2
    assert body["helpers"] == ["USchoolsOutTestHelpers::GetJanitorState",
                               "USchoolsOutTestHelpers::GetPlayerSpeed"]


def test_helpers_grep_filters_by_name_or_category(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"ListTestHelpersJson": _HELPERS_JSON})
    assert cli.main(["helpers", "--grep", "janitor", "--names"]) == 0
    assert _out(capsys)["helpers"] == ["USchoolsOutTestHelpers::GetJanitorState"]


def test_rc_ListTestHelpers_is_routed_to_the_json_twin(monkeypatch, capsys):
    """`uap rc ListTestHelpers` is the documented incantation and must keep its data.

    RemoteControl's preset-call route filters serialized properties down to the function's
    own out/return params, so the TArray<FAgentHelperDescriptor> return arrives as
    [{},{},...] -- 13 helpers, zero usable information. The CLI transparently calls the
    plugin's JSON-string twin instead.
    """
    seen = _stub_rc(monkeypatch, {"ListTestHelpersJson": _HELPERS_JSON})
    assert cli.main(["rc", "ListTestHelpers"]) == 0
    body = _out(capsys)
    assert [c[0] for c in seen] == ["ListTestHelpersJson"]
    assert body["via"] == "ListTestHelpersJson"
    assert body["result"]["helpers"][0]["name"].endswith("GetJanitorState")


def test_rc_passthrough_is_unaffected(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"GetPluginVersion": "0.0.1"})
    assert cli.main(["rc", "GetPluginVersion"]) == 0
    assert seen[0][0] == "GetPluginVersion"
    assert _out(capsys)["result"] == "0.0.1"


# --- P1: sustained input ----------------------------------------------------------------

def test_input_hold_sends_holdkey_and_does_not_block(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"HoldKey": json.dumps(
        {"ok": True, "key": "W", "seconds": 3.0, "pressed": True})})
    monkeypatch.setattr(cli.time, "sleep", lambda s: pytest.fail("hold must not block by default"))
    assert cli.main(["input", "hold", "W", "--seconds", "3"]) == 0
    assert seen[0][0] == "HoldKey"
    assert seen[0][1] == {"KeyName": "W", "Seconds": 3.0}
    body = _out(capsys)
    assert body["ok"] and body["key"] == "W" and body["pressed"] is True


def test_input_axis_drives_a_vr_thumbstick(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"HoldAxis": json.dumps(
        {"ok": True, "key": "OculusTouch_Left_Thumbstick_Y", "value": 1.0,
         "seconds": 2.5, "pressed": True})})
    assert cli.main(["input", "axis", "OculusTouch_Left_Thumbstick_Y", "1.0",
                     "--seconds", "2.5"]) == 0
    assert seen[0][1] == {"AxisKeyName": "OculusTouch_Left_Thumbstick_Y",
                          "Value": 1.0, "Seconds": 2.5}
    assert _out(capsys)["ok"] is True


# --- Regression: a refused hold must leave NO key pressed -------------------------------
# `uap input hold C` refused with a guessed "unknown key name" while having ALREADY pressed C:
# the pawn was left permanently crouched, `input status` showed nothing held, and `release`
# could not clear it. Root cause was reading UGameViewportClient::InputKey's "handled" bit as
# a success signal (it is false for every key under Enhanced Input). The plugin now validates
# before pressing and reports `pressed:false` on refusal, which is the contract asserted here.

def test_a_refused_hold_reports_that_it_pressed_nothing(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"HoldKey": json.dumps(
        {"ok": False, "key": "NotAKey", "pressed": False,
         "error": "no key named 'NotAKey' in this engine's FKey registry. Use the exact "
                  "FKey name (e.g. W, C, LeftControl, SpaceBar)."})})
    assert cli.main(["input", "hold", "NotAKey"]) == 1
    body = _out(capsys)
    assert body["ok"] is False
    assert body["pressed"] is False, "a refused hold must have zero side effects"


def test_cli_relays_the_plugins_reason_and_never_invents_one(monkeypatch, capsys):
    """The CLI used to print 'unknown key name' for ANY false, which was wrong for a valid
    key and sent a live investigation after a validation table that does not exist."""
    _stub_rc(monkeypatch, {"HoldKey": json.dumps(
        {"ok": False, "key": "W", "pressed": False,
         "error": "no live game viewport is accepting input -- start PIE first"})})
    assert cli.main(["input", "hold", "W"]) == 1
    body = _out(capsys)
    assert body["error"] == "no live game viewport is accepting input -- start PIE first"
    assert "unknown key name" not in body["error"]


@pytest.mark.parametrize("key", ["C", "LeftControl", "SpaceBar", "Gamepad_LeftY"])
def test_real_fkeys_are_passed_through_untouched(key, monkeypatch, capsys):
    """C and LeftControl are real FKeys. The CLI must not filter key names against any list
    of its own -- validation belongs to the engine's FKey registry."""
    seen = _stub_rc(monkeypatch, {"HoldKey": json.dumps(
        {"ok": True, "key": key, "seconds": 1.0, "pressed": True})})
    assert cli.main(["input", "hold", key]) == 0
    assert seen[0][1]["KeyName"] == key


# --- Regression: release must be able to recover a key the registry lost ----------------

def test_release_all_is_the_recovery_path(monkeypatch, capsys):
    """Bare `input release` must clear keys the registry never knew about, so one stuck key
    cannot silently corrupt every later test in the same PIE session."""
    seen = _stub_rc(monkeypatch, {"ReleaseHeldInput": json.dumps(
        {"ok": True, "released": 1, "controllers_flushed": 1, "flushed": True})})
    assert cli.main(["input", "release", "--all"]) == 0
    assert seen[0][1] == {"KeyName": ""}
    body = _out(capsys)
    assert body["released"] == 1
    assert body["flushed"] is True


def test_release_by_name_force_releases_an_unregistered_key(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"ReleaseHeldInput": json.dumps(
        {"ok": True, "key": "C", "released": 0, "was_held": False,
         "forced": True, "down_before": True})})
    assert cli.main(["input", "release", "C"]) == 0
    assert seen[0][1] == {"KeyName": "C"}
    body = _out(capsys)
    assert body["forced"] is True
    assert body["down_before"] is True, "reports that it really was stuck before the release"


def test_input_status_reports_engine_ground_truth(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"GetHeldInput": json.dumps({"ok": True, "held": [
        {"key": "W", "analog": False, "value": 1.0, "remaining_seconds": 1.2, "down": True}]})})
    assert cli.main(["input", "status"]) == 0
    held = _out(capsys)["held"]
    assert held[0]["key"] == "W"
    assert held[0]["down"] is True


# --- P7: frame-rate sampling ------------------------------------------------------------

def test_sample_start_waits_then_reads_and_derives_stats(monkeypatch, capsys):
    series = {"ok": True, "active": False, "object": "PlayerCameraManager",
              "property": "WorldLocation", "count": 3, "samples": [
                  {"t": 0.000, "v": {"x": 0.0, "y": 0.0, "z": 0.0}},
                  {"t": 0.011, "v": {"x": 1.0, "y": 0.0, "z": 0.0}},
                  {"t": 0.022, "v": {"x": 5.0, "y": 0.0, "z": 0.0}}]}
    _stub_rc(monkeypatch, {
        "StartPropertySample": json.dumps({"ok": True, "object": "PlayerCameraManager"}),
        "ReadPropertySample": json.dumps(series),
    })
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.main(["sample", "start", "PlayerCameraManager", "WorldLocation",
                     "--seconds", "1"]) == 0
    body = _out(capsys)
    assert body["count"] == 3
    # deltas are 1.0 then 4.0 -> the max IS the judder spike a 1Hz sample cannot see
    assert body["stats"]["delta_max"] == 4.0
    assert body["stats"]["delta_mean"] == 2.5


def test_sample_start_reports_a_bad_object_path(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"StartPropertySample": json.dumps(
        {"ok": False, "error": "no actor named/containing 'Nope' in the live world"})})
    assert cli.main(["sample", "start", "Nope", "WorldLocation"]) == 1
    assert "no actor" in _out(capsys)["error"]


def test_sample_summary_drops_the_raw_series(monkeypatch, capsys):
    _stub_rc(monkeypatch, {
        "StartPropertySample": json.dumps({"ok": True}),
        "ReadPropertySample": json.dumps(
            {"ok": True, "count": 2, "samples": [{"t": 0.0, "v": 1.0}, {"t": 0.01, "v": 2.0}]}),
    })
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.main(["sample", "start", "PlayerPawn", "X", "--summary"]) == 0
    body = _out(capsys)
    assert "samples" not in body
    assert body["stats"]["delta_max"] == 1.0


def test_sample_stats_ignores_a_single_sample():
    assert cli._sample_stats([{"t": 0.0, "v": 1.0}]) == {}


# --- named concurrent sample series -----------------------------------------------------

def _live_with_series(monkeypatch, has_arg=True):
    args = {"SeriesName": "FString"} if has_arg else {}
    monkeypatch.setattr(cli, "_live_contract", lambda project: {
        "StartPropertySample": args, "ReadPropertySample": args, "StopPropertySample": args})


def test_sample_unnamed_sends_no_series_name(monkeypatch, capsys):
    """Backward compat: a call with no --name is byte-for-byte what it always was."""
    seen = _stub_rc(monkeypatch, {"StartPropertySample": json.dumps({"ok": True}),
                                  "ReadPropertySample": json.dumps({"ok": True, "samples": []})})
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    assert cli.main(["sample", "start", "PlayerPawn", "WorldLocation"]) == 0
    assert all("SeriesName" not in p for _, p, _ in seen)


def test_two_named_series_stay_independent(monkeypatch, capsys):
    _live_with_series(monkeypatch)
    seen = _stub_rc(monkeypatch, {
        "StartPropertySample": json.dumps({"ok": True, "replaced": False}),
        "ReadPropertySample": lambda p: json.dumps(
            {"ok": True, "name": p["SeriesName"], "count": 2,
             "samples": [{"t": 0.0, "v": 1.0}, {"t": 0.01, "v": 2.0}]}),
        "StopPropertySample": "true"})
    for n in ("pawn", "fps"):
        assert cli.main(["sample", "start", "PlayerPawn", "WorldLocation", "--name", n,
                         "--no-wait"]) == 0
        assert _out(capsys)["name"] == n
    starts = [p["SeriesName"] for f, p, _ in seen if f == "StartPropertySample"]
    assert starts == ["pawn", "fps"]
    for n in ("pawn", "fps"):
        assert cli.main(["sample", "read", "--name", n]) == 0
        assert _out(capsys)["name"] == n
    assert cli.main(["sample", "stop", "--name", "pawn"]) == 0
    assert seen[-1] == ("StopPropertySample", {"SeriesName": "pawn"}, seen[-1][2])
    assert cli.main(["sample", "stop", "--all"]) == 0
    assert seen[-1][1] == {"SeriesName": "*"}


def test_sample_restart_of_same_name_warns_it_replaced(monkeypatch, capsys):
    _live_with_series(monkeypatch)
    _stub_rc(monkeypatch, {"StartPropertySample": json.dumps({"ok": True, "replaced": True})})
    assert cli.main(["sample", "start", "PlayerPawn", "X", "--name", "a", "--no-wait"]) == 0
    body = _out(capsys)
    assert body["replaced"] is True and "REPLACED" in body["warning"]


def test_named_sample_on_old_plugin_is_refused_not_run_unnamed(monkeypatch, capsys):
    """An old plugin would drop SeriesName and REPLACE the unnamed series: refuse instead."""
    _live_with_series(monkeypatch, has_arg=False)
    seen = _stub_rc(monkeypatch, {})
    assert cli.main(["sample", "start", "PlayerPawn", "X", "--name", "a", "--no-wait"]) == 1
    assert "SeriesName" in _out(capsys)["error"]
    assert seen == []


def test_sample_name_may_not_contain_the_wildcard(monkeypatch, capsys):
    _stub_rc(monkeypatch, {})
    assert cli.main(["sample", "read", "--name", "a*"]) == 1
    assert "'*'" in _out(capsys)["error"]


def test_sample_read_of_unknown_name_lists_held_series(monkeypatch, capsys):
    _live_with_series(monkeypatch)
    _stub_rc(monkeypatch, {"ReadPropertySample": json.dumps(
        {"ok": False, "error": "no sample series named 'zz'", "series": ["fps", "pawn"]})})
    assert cli.main(["sample", "read", "--name", "zz"]) == 1
    assert _out(capsys)["series"] == ["fps", "pawn"]


# --- P5: log verb -----------------------------------------------------------------------

_LOG_JSON = json.dumps({"cursor": 42, "lines": [
    {"cursor": 40, "category": "LogJanitor", "verbosity": "Log", "message": "Catch windup"},
    {"cursor": 41, "category": "LogTemp", "verbosity": "Log", "message": "unrelated"},
]})


def test_log_tail_grabs_a_cursor_then_reads(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"GetLogCursor": 100, "GetLogsSince": _LOG_JSON})
    assert cli.main(["log", "tail", "--lines", "10"]) == 0
    assert [c[0] for c in seen] == ["GetLogCursor", "GetLogsSince"]
    assert seen[1][1]["AfterCursor"] == 90
    body = _out(capsys)
    assert body["count"] == 2 and body["cursor"] == 42


def test_log_grep_filters_messages(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"GetLogCursor": 100, "GetLogsSince": _LOG_JSON})
    assert cli.main(["log", "tail", "--grep", "catch"]) == 0
    body = _out(capsys)
    assert body["count"] == 1
    assert body["lines"][0]["category"] == "LogJanitor"


def test_log_since_uses_the_supplied_cursor(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"GetLogsSince": _LOG_JSON})
    assert cli.main(["log", "since", "--since", "37"]) == 0
    assert seen[0][1]["AfterCursor"] == 37


def test_log_since_survives_non_ascii_under_cp1252_stdout(monkeypatch):
    import io
    text = "café straße ← 中文"
    payload = json.dumps({"cursor": 42, "lines": [
        {"cursor": 41, "category": "LogTemp", "verbosity": "Log", "message": text}]},
        ensure_ascii=False)
    _stub_rc(monkeypatch, {"GetLogsSince": payload})
    raw = io.BytesIO()
    fake = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr("sys.stdout", fake)
    assert cli.main(["log", "since", "--since", "37"]) == 0
    fake.flush()
    assert b"caf" in raw.getvalue()


def test_main_never_crashes_printing_non_ascii_on_cp1252_stdout(monkeypatch):
    """Any raw print of Unreal log text (not json-escaped) must not raise on a cp1252 stdout."""
    import io
    raw = io.BytesIO()
    fake = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", write_through=True)
    monkeypatch.setattr("sys.stdout", fake)
    monkeypatch.setattr(cli, "_run_parsed",
                        lambda a: print("café straße ← 中文") or 0)
    assert cli.main(["log", "since", "--since", "37"]) == 0
    fake.flush()
    assert "café".encode("utf-8") in raw.getvalue()


def test_log_since_accepts_a_positional_cursor(monkeypatch, capsys):
    """`uap help` documents `log since <cursor>` positionally; argparse used to reject it, so
    the documented incantation was an error."""
    seen = _stub_rc(monkeypatch, {"GetLogsSince": _LOG_JSON})
    assert cli.main(["log", "since", "37"]) == 0
    assert seen[0][1]["AfterCursor"] == 37


def test_help_text_matches_the_log_since_syntax():
    """The catalog and the parser must not disagree about how a verb is invoked: `uap help`
    showed the positional form while argparse only accepted --since."""
    lines = [ln for ln in cli._HELP_CATALOG.splitlines() if "uap log since" in ln]
    assert lines, "help catalog should document `uap log since`"
    for line in lines:
        tokens = line.split()
        cursor_arg = tokens[tokens.index("since") + 1]
        # Every form the help shows passes a cursor positionally; it must parse.
        assert not cursor_arg.startswith("-"), f"help shows a flag, not a positional: {line}"
        assert cli.build_parser().parse_args(["log", "since", "42"]).cursor == 42


def test_log_bad_regex_is_a_usage_error(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"GetLogCursor": 5, "GetLogsSince": _LOG_JSON})
    assert cli.main(["log", "tail", "--grep", "("]) == 2


def test_log_cursor_verb(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"GetLogCursor": 77})
    assert cli.main(["log", "cursor"]) == 0
    assert _out(capsys)["cursor"] == 77


# --- P6: VR preview ---------------------------------------------------------------------

def test_pie_start_defaults_to_flat_mode(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"StartPIEMode": json.dumps({"ok": True, "mode": "flat"}),
                                  "IsInPIE": True})
    assert cli.main(["pie", "start"]) == 0
    assert seen[0][1] == {"Mode": "flat"}


def test_pie_start_vr_requests_vr_preview(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"StartPIEMode": json.dumps({"ok": True, "mode": "vr"}),
                                  "IsInPIE": True})
    assert cli.main(["pie", "start", "--mode", "vr"]) == 0
    assert seen[0][1] == {"Mode": "vr"}
    body = _out(capsys)
    assert body["mode"] == "vr"
    # VR Preview waits for the live world exactly like flat does -- an unattended VR session is
    # the same incident with a headset attached.
    assert body["playing"] is True
    assert [c[0] for c in seen] == ["StartPIEMode", "IsInPIE"]


def test_pie_start_vr_without_a_headset_fails_loudly(monkeypatch, capsys):
    """It must NOT quietly fall back to flat PIE -- that makes an HMD-only bug look absent."""
    _stub_rc(monkeypatch, {"StartPIEMode": json.dumps(
        {"ok": False, "mode": "vr", "error": "no HMD connected; connect the headset"})})
    assert cli.main(["pie", "start", "--mode", "vr"]) == 1
    assert "no HMD connected" in _out(capsys)["error"]


# --- P4: --agent accepted everywhere ----------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["report", "note", "hello"],
    ["report", "assert", "label", "pass", "evidence"],
    ["report", "finish", "pass", "summary"],
    ["report", "start", "question"],
    ["help"],
])
def test_agent_flag_is_accepted_on_non_editor_verbs(argv, tmp_path, monkeypatch):
    """AGENTS.md tells agents to pass the SAME --agent token on every related call, so a verb
    that hard-errors on it ('unrecognized arguments: --agent') breaks the whole run."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    parsed = cli.build_parser().parse_args(argv + ["--agent", "tok-123", "--project", "P"])
    assert parsed.agent == "tok-123"
    # --project is the same class of trap and is accepted (ignored) everywhere too.
    assert parsed.project == "P"


def test_agent_flag_still_reaches_editor_verbs():
    parsed = cli.build_parser().parse_args(["rc", "GetPluginVersion", "--agent", "tok-123"])
    assert parsed.agent == "tok-123"
    assert parsed.project is not None


def test_every_verb_accepts_agent_and_project():
    """One flag set across the whole CLI. A verb that rejects either breaks a run mid-flight."""
    p = cli.build_parser()
    for argv in (["status"], ["rc", "F"], ["exec", "x"], ["exec-file", "f"],
                 ["pie", "start"], ["pie", "wait", "5"], ["pie", "stop"],
                 ["read-ui"], ["click", "x"], ["tab", "t"], ["nav", "up"],
                 ["screenshot", "f.png"], ["helpers"],
                 ["input", "hold", "W"], ["input", "axis", "K", "1"],
                 ["input", "release", "--all"], ["input", "status"],
                 ["sample", "start", "PlayerPawn", "X"], ["sample", "read"],
                 ["log", "tail"], ["log", "since"], ["log", "cursor"],
                 ["report", "start", "q"], ["report", "assert", "l", "pass", "e"],
                 ["report", "note", "n"], ["report", "diag"],
                 ["report", "screenshot", "f"], ["report", "finish", "pass", "s"],
                 ["lease", "status"], ["lease", "acquire", "exclusive"],
                 ["lease", "release"], ["lease", "heartbeat"], ["help"], ["tools"]):
        parsed = p.parse_args(argv + ["--agent", "tok", "--project", "P"])
        assert parsed.agent == "tok", argv
        assert parsed.project == "P", argv
        assert callable(getattr(parsed, "func", None)), argv


# --- error shape ------------------------------------------------------------------------

def test_transport_errors_surface_a_machine_readable_code(monkeypatch, capsys):
    def boom(func, params, project=None):
        raise AgentError(ErrorCode.UE_CONNECTION_RESET, "reset", retry_hint="retry")

    monkeypatch.setattr(cli, "_rc_call", boom)
    assert cli.main(["log", "cursor"]) == 1
    body = _out(capsys)
    assert body["code"] == "UE_CONNECTION_RESET"
    assert body["retryable"] is True
    assert body["retry_hint"] == "retry"


# --- CLI/plugin version skew ------------------------------------------------------------
# Every project vendors its own plugin copy while sharing ONE CLI, so a CLI that calls a new
# verb unconditionally breaks every project that has not synced+rebuilt. These pin the two
# halves of the contract: skew degrades or is named, a REAL failure is never masked.

_RC_404 = 'Remote Control preset call returned 404: "Unable to resolve the preset field."'


def _missing(*funcs):
    """Table entry that 404s exactly like RemoteControl does for an unexported UFUNCTION."""
    def raise_404(_params):
        raise AgentError(ErrorCode.UE_UNREACHABLE, _RC_404, recoverable=False)
    return {f: raise_404 for f in funcs}


def test_pie_start_flat_falls_back_when_plugin_predates_start_pie_mode(monkeypatch, capsys):
    """An older plugin copy has StartPIE but not StartPIEMode. Flat PIE is the SAME session
    either way, so it must keep working instead of surfacing a raw 404."""
    seen = _stub_rc(monkeypatch, {**_missing("StartPIEMode"), "StartPIE": True,
                                  "IsInPIE": True})
    assert cli.main(["pie", "start"]) == 0
    body = _out(capsys)
    assert body["ok"] and body["mode"] == "flat" and body["via"] == "StartPIE"
    # The legacy start still WAITS -- the degraded path is about which verb starts PIE, not
    # about whether the caller is handed a live world.
    assert [c[0] for c in seen] == ["StartPIEMode", "StartPIE", "IsInPIE"]
    assert body["playing"] is True
    # The fallback must not be silent: say the plugin is behind and what to do about it.
    assert "rebuild" in body["note"].lower()


def test_pie_start_vr_refuses_instead_of_falling_back_to_flat(monkeypatch, capsys):
    """Flat PIE is not a substitute for VR Preview -- it takes neither the OpenXR path nor any
    IsHeadMountedDisplayEnabled() branch, so a silent downgrade hides exactly the bugs
    --mode vr exists to find. StartPIE must never be called here."""
    seen = _stub_rc(monkeypatch, _missing("StartPIEMode"))   # StartPIE would raise "unexpected"
    assert cli.main(["pie", "start", "--mode", "vr", "--project", "PBW"]) == 1
    body = _out(capsys)
    assert [c[0] for c in seen] == ["StartPIEMode"]
    assert "404" not in body["error"]
    assert "StartPIEMode" in body["error"] and "rebuild PBW" in body["error"]
    assert body["retryable"] is False


def test_pie_start_real_failure_is_not_masked_by_the_fallback(monkeypatch, capsys):
    """The verb EXISTS and refused (HTTP 200 + an ok:false envelope). That is a real error --
    retrying it through the legacy verb would turn a refusal into a fake success."""
    seen = _stub_rc(monkeypatch, {"StartPIEMode": json.dumps(
        {"ok": False, "mode": "flat", "error": "no editor world"})})
    assert cli.main(["pie", "start"]) == 1
    assert [c[0] for c in seen] == ["StartPIEMode"]
    assert _out(capsys)["error"] == "no editor world"


def test_pie_start_transport_failure_is_not_mistaken_for_skew(monkeypatch, capsys):
    """A dead editor is not an old plugin. Only an unresolvable-field 404 is skew."""
    def dead(_params):
        raise AgentError(ErrorCode.UE_UNREACHABLE, "Could not reach Remote Control at :30010")
    seen = _stub_rc(monkeypatch, {"StartPIEMode": dead})
    assert cli.main(["pie", "start"]) == 1
    assert [c[0] for c in seen] == ["StartPIEMode"]
    assert "Could not reach" in _out(capsys)["error"]


@pytest.mark.parametrize("argv,func", [
    (["input", "hold", "W", "--seconds", "1"], "HoldKey"),
    (["input", "axis", "Gamepad_LeftX", "1.0", "--seconds", "1"], "HoldAxis"),
    (["input", "release", "--all"], "ReleaseHeldInput"),
    (["input", "status"], "GetHeldInput"),
    (["sample", "start", "/Obj", "Velocity", "--seconds", "1"], "StartPropertySample"),
    (["sample", "read"], "ReadPropertySample"),
    (["log", "cursor"], "GetLogCursor"),
    (["read-ui"], "DumpViewportUI"),
    (["tab", "Settings"], "SelectTab"),
    (["nav", "down"], "NavigateUI"),
])
def test_newer_verbs_name_the_skew_instead_of_leaking_a_404(argv, func, monkeypatch, capsys):
    """No older verb answers these questions, so there is nothing to fall back to -- but the
    CLI still must not hand back RemoteControl's 404, which reads as a broken editor."""
    _stub_rc(monkeypatch, _missing(func))
    assert cli.main(argv + ["--project", "PBW"]) == 1
    err = _out(capsys)["error"]
    assert func in err and "rebuild PBW" in err and "404" not in err


def test_helpers_transport_failure_is_not_reported_as_an_old_plugin(monkeypatch, capsys):
    """ListTestHelpersJson has a legacy twin, so it DOES fall back -- but only on a 404."""
    def dead(_params):
        raise AgentError(ErrorCode.UE_UNREACHABLE, "Could not reach Remote Control at :30010")
    seen = _stub_rc(monkeypatch, {"ListTestHelpersJson": dead})
    assert cli.main(["helpers"]) == 1
    assert [c[0] for c in seen] == ["ListTestHelpersJson"]      # legacy twin not attempted
    assert "Could not reach" in _out(capsys)["error"]


def test_helpers_falls_back_and_explains_on_a_404(monkeypatch, capsys):
    _stub_rc(monkeypatch, {**_missing("ListTestHelpersJson"), "ListTestHelpers": [{}, {}]})
    assert cli.main(["helpers"]) == 1
    err = _out(capsys)["error"]
    assert "ListTestHelpersJson" in err and "Rebuild the plugin" in err


# --- mouse position inside a CAPTURED viewport (ClickUp 17tm466fbyj) -------------------
#
# The defect these cover is not a crash, it is a SUCCESS: with the PIE viewport holding
# mouse capture the pointer cannot be moved, so the old chain clicked 0,0, hit nothing and
# returned ok:true. Everything here is about that shape -- the position must survive the
# wire, and "nothing was under it" must not read as success.

def test_mouse_move_sends_the_coordinates_and_relays_the_plugin_envelope(monkeypatch, capsys):
    _stub_rc(monkeypatch, {"SetMousePosition": json.dumps({
        "ok": True, "x": 1754.0, "y": 989.0, "os_cursor_moved": False,
        "game_mouse_set": True, "hit": "SBox > SButton"})})
    assert cli.main(["input", "mouse", "move", "1754", "989"]) == 0
    body = _out(capsys)
    assert (body["x"], body["y"]) == (1754.0, 989.0)
    # Reported, not hidden: under capture the OS cursor does NOT move, and a caller who needs
    # the real pointer has to be able to see that.
    assert body["os_cursor_moved"] is False
    assert body["hit"] == "SBox > SButton"


def test_mouse_click_without_coordinates_sends_EMPTY_not_zero(monkeypatch, capsys):
    """0.0 is a VALID position -- the top-left corner -- so "omitted" cannot be sent as 0.

    RemoteControl zero-initialises the argument struct, so an omitted float arrives as 0.0
    and the plugin cannot tell it from a deliberate click at the origin. That is exactly the
    silent miss this verb replaces, so the coordinates go on the wire as strings.
    """
    seen = _stub_rc(monkeypatch, {"ClickMouse": json.dumps(
        {"ok": True, "clicked": True, "hit": "SButton"})})
    assert cli.main(["input", "mouse", "click"]) == 0
    params = seen[0][1]
    assert params["X"] == "" and params["Y"] == ""
    assert params["Button"] == "Left"


def test_mouse_click_with_coordinates_passes_them_as_strings(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"ClickMouse": json.dumps(
        {"ok": True, "clicked": True, "hit": "SButton"})})
    assert cli.main(["input", "mouse", "click", "1754", "989", "--button", "right"]) == 0
    params = seen[0][1]
    assert (params["X"], params["Y"], params["Button"]) == ("1754.0", "989.0", "Right")


def test_mouse_click_that_hits_NOTHING_fails_instead_of_reporting_ok(monkeypatch, capsys):
    """The whole point. The events were delivered; they landed on no widget. That is a FAIL.

    Reporting it as ok:true is what let `uap click "DEV"` claim success while the menu never
    changed, and cost a full investigation before anyone doubted the result.
    """
    _stub_rc(monkeypatch, {"ClickMouse": json.dumps({
        "ok": True, "clicked": True, "hit": "",
        "warning": "no Slate widget at 0,0, so the click hit nothing"})})
    assert cli.main(["input", "mouse", "click"]) == 1
    body = _out(capsys)
    assert body["ok"] is False
    assert "hit nothing" in body["error"]


def test_click_by_label_uses_ClickMouse_and_not_the_cursor_reading_chain(monkeypatch, capsys):
    """`uap click "<label>"` must go out on the positioned verb.

    InjectMouseMove + InjectMouseButton take the click position from the OS cursor, which a
    captured viewport pins -- so reaching for them here is the original bug.
    """
    seen = _stub_rc(monkeypatch, {
        "DumpViewportUI": json.dumps({"available": True, "texts": [
            {"text": "DEV", "x": 1754.0, "y": 989.0, "focused": False}]}),
        "ClickMouse": json.dumps({"ok": True, "clicked": True, "hit": "SButton"}),
    })
    assert cli.main(["click", "DEV"]) == 0
    called = [f for f, _p, _pr in seen]
    assert "ClickMouse" in called
    assert "InjectMouseButton" not in called and "InjectMouseMove" not in called


def test_click_by_label_fails_when_the_label_matched_but_nothing_was_under_it(monkeypatch, capsys):
    _stub_rc(monkeypatch, {
        "DumpViewportUI": json.dumps({"available": True, "texts": [
            {"text": "DEV", "x": 1754.0, "y": 989.0, "focused": False}]}),
        "ClickMouse": json.dumps({"ok": True, "clicked": True, "hit": ""}),
    })
    assert cli.main(["click", "DEV"]) == 1
    assert _out(capsys)["ok"] is False


def test_click_by_label_degrades_loudly_on_a_plugin_without_ClickMouse(monkeypatch, capsys):
    """A plugin copy too old to have the verb still clicks -- but must not imply proof."""
    def _missing(_params):
        raise AgentError(ErrorCode.UE_UNREACHABLE, "RemoteControl returned 404", recoverable=False)

    seen = _stub_rc(monkeypatch, {
        "DumpViewportUI": json.dumps({"available": True, "texts": [
            {"text": "DEV", "x": 1754.0, "y": 989.0, "focused": False}]}),
        "ClickMouse": _missing,
        "InjectMouseMove": True,
        "InjectMouseButton": True,
    })
    assert cli.main(["click", "DEV"]) == 0
    body = _out(capsys)
    assert "degraded" in body
    assert "0,0" in body["degraded"]
    assert "InjectMouseButton" in [f for f, _p, _pr in seen]


def test_log_tail_accepts_the_positional_line_count():
    """`uap log tail 400` used to die with "unrecognized arguments: 400" (ClickUp 17tm466ft7z).

    `log since` already took its positional, so the inconsistency was the trap: the form that
    reads naturally worked for one subverb and was an error for the other.
    """
    parser = cli.build_parser()
    assert parser.parse_args(["log", "tail", "400"]).count == 400
    assert parser.parse_args(["log", "tail", "--lines", "400"]).lines == 400
    assert parser.parse_args(["log", "tail"]).count is None
