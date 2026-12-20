from unreal_agent_player.cli import main


def _own_pie(agent, project=""):
    """Record `agent` as the starter of the PIE session, as `uap pie start` does."""
    import time

    from unreal_agent_player import coordination
    coordination.note_pie_started(project or None, agent=agent, requested_at=time.time())


def test_report_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    # `report finish` now best-effort stops PIE (an RC call). Pin an unreachable RC port so that
    # call fails fast and deterministically instead of touching a live editor on this machine.
    monkeypatch.setenv("UAP_RC_PORT", "1")
    assert main(["report", "start", "does the door open"]) == 0
    assert main(["report", "assert", "door opens", "pass", "bIsOpen=true"]) == 0
    assert main(["report", "finish", "pass", "verified"]) == 0
    # Only count run dirs -- infra like the .rcports port cache also lives under UAP_REPORTS_DIR.
    runs = [p for p in tmp_path.iterdir() if p.is_dir() and not p.name.startswith(".")]
    assert len(runs) == 1
    html = (runs[0] / "index.html").read_text(encoding="utf-8")
    assert "door opens" in html
    assert not (tmp_path / ".active").exists()  # cleared on finish


def test_report_finish_autostops_pie(tmp_path, monkeypatch, capsys):
    """finish must CONFIRM the teardown, not merely fire a stop. `pie_stopped` is a claim the
    next agent acts on, so it may only be true once PIE is observed gone."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    import json

    from unreal_agent_player import cli
    calls = []
    polls = {"left": 1}      # still in progress for one poll, then gone

    def fake_rc(func, params, project=None):
        calls.append(func)
        if func == "StopPIEEx":
            return json.dumps({"ok": True, "was_playing": True,
                               "cancelled_queued_start": False, "in_progress": True})
        if func == "IsPIEInProgress":
            polls["left"] -= 1
            return polls["left"] >= 0
        return None

    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    _own_pie("a1")
    assert main(["report", "start", "t", "--agent", "a1"]) == 0
    assert main(["report", "finish", "pass", "done", "--agent", "a1"]) == 0
    assert "StopPIEEx" in calls and calls.count("IsPIEInProgress") == 2
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["pie_stopped"] is True and "pie_stop_error" not in body


def test_report_finish_reports_a_stop_that_did_not_take(tmp_path, monkeypatch, capsys):
    """A stop that never completed must not be reported as a clean editor -- that is exactly how
    the next agent ends up driving a live PIE session."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_PIE_STOP_TIMEOUT", "2")
    import json

    from unreal_agent_player import cli

    def fake_rc(func, params, project=None):
        if func == "StopPIEEx":
            return json.dumps({"ok": True, "was_playing": True,
                               "cancelled_queued_start": False, "in_progress": True})
        return True if func == "IsPIEInProgress" else None    # never goes away

    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    # Drive the stop loop's wall clock instead of sleeping for real.
    clock = {"now": 0.0}
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(cli.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    _own_pie("a1")
    assert main(["report", "start", "t", "--agent", "a1"]) == 0
    assert main(["report", "finish", "pass", "done", "--agent", "a1"]) == 0     # still renders
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["pie_stopped"] is False
    assert "NOT free" in body["pie_stop_error"]


def test_report_finish_keep_pie_skips_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    from unreal_agent_player import cli
    calls = []
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, project=None: calls.append(f))
    assert main(["report", "start", "t"]) == 0
    assert main(["report", "finish", "pass", "done", "--keep-pie"]) == 0
    assert calls == []  # --keep-pie makes finish touch the editor not at all


def test_assert_without_start_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    assert main(["report", "assert", "x", "pass", "y"]) == 2


def _live_pie_rc(calls):
    import json

    def fake_rc(func, params, project=None):
        calls.append(func)
        if func == "IsPIEInProgress":
            return True
        if func == "StopPIEEx":
            return json.dumps({"ok": True, "was_playing": True, "in_progress": False})
        return None
    return fake_rc


def test_report_finish_leaves_pie_it_does_not_own(tmp_path, monkeypatch, capsys):
    """17tm466wp41: on a shared editor, finish by a non-owner must not stop someone else's PIE."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    import json

    from unreal_agent_player import cli
    calls = []
    monkeypatch.setattr(cli, "_rc_call", _live_pie_rc(calls))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    _own_pie("owner-agent")
    assert main(["report", "start", "t", "--agent", "other"]) == 0
    assert main(["report", "finish", "pass", "done", "--agent", "other"]) == 0
    assert "StopPIEEx" not in calls
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["pie_stopped"] is False
    assert "owner-agent" in body["pie_left_running"]


def test_report_finish_exclusive_lease_holder_stops_pie(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    import json

    from unreal_agent_player import cli, coordination
    calls = []
    live = {"on": True}

    def fake_rc(func, params, project=None):
        calls.append(func)
        if func == "StopPIEEx":
            live["on"] = False
            return json.dumps({"ok": True, "was_playing": True, "in_progress": True})
        return live["on"] if func == "IsPIEInProgress" else None
    monkeypatch.setattr(cli, "_rc_call", fake_rc)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    coordination.acquire(None, "exclusive", agent="holder", reason="pie")
    assert main(["report", "start", "t", "--agent", "holder"]) == 0
    assert main(["report", "finish", "pass", "done", "--agent", "holder"]) == 0
    assert "StopPIEEx" in calls
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["pie_stopped"] is True and "pie_left_running" not in body


def test_report_finish_non_owner_no_pie_is_quiet(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    import json

    from unreal_agent_player import cli
    calls = []
    monkeypatch.setattr(cli, "_rc_call", lambda f, p, project=None: calls.append(f) or False)
    assert main(["report", "start", "t", "--agent", "other"]) == 0
    assert main(["report", "finish", "pass", "done", "--agent", "other"]) == 0
    assert "StopPIEEx" not in calls
    body = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert body["pie_stopped"] is False and "pie_left_running" not in body


def _finish_html(tmp_path):
    runs = [p for p in tmp_path.iterdir() if p.is_dir() and not p.name.startswith(".")]
    return (runs[0] / "index.html").read_text(encoding="utf-8")


def test_report_finish_summary_flag_alias(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_RC_PORT", "1")
    assert main(["report", "start", "t"]) == 0
    long = "LONGSUMMARY " + "x" * 4000
    assert main(["report", "finish", "pass", "--summary", long]) == 0
    assert long in _finish_html(tmp_path)


def test_report_finish_summary_flag_leading_dash(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_RC_PORT", "1")
    assert main(["report", "start", "t"]) == 0
    assert main(["report", "finish", "fail", "--summary=-dashy text"]) == 0
    assert "-dashy text" in _finish_html(tmp_path)


def test_report_finish_summary_missing_or_twice_keeps_report_open(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setenv("UAP_RC_PORT", "1")
    assert main(["report", "start", "t"]) == 0
    assert main(["report", "finish", "pass"]) == 2
    assert main(["report", "finish", "pass", "a", "--summary", "b"]) == 2
    assert "NOT finished" in capsys.readouterr().err
    assert (tmp_path / ".active").exists()
    assert main(["report", "finish", "pass", "ok"]) == 0
