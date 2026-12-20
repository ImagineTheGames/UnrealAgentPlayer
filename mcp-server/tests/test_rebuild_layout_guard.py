"""Rebuild broker layout guard (ClickUp 17tm467hhqf): a restart that raced a header edit may link
a DLL with mixed class layouts, so it is repeated, never reported ok. No editor is touched."""
from __future__ import annotations

import os

import pytest

from unreal_agent_player import rebuild_broker as rb
from tests.test_rebuild_broker import (  # noqa: F401  (fixtures)
    P, FakeRestart, clock, proj_root, spawns, _state)


def _touch(path, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_scan_finds_only_newer_compiled_sources(proj_root):
    t = 1_000_000.0
    _touch(proj_root / "Source" / "Mod" / "Old.h", t - 50)
    _touch(proj_root / "Source" / "Mod" / "New.h", t + 100)
    _touch(proj_root / "Source" / "Mod" / "New.cpp", t + 50)
    _touch(proj_root / "Plugins" / "Plug" / "Source" / "P.h", t + 200)
    _touch(proj_root / "Source" / "Mod" / "Mod.Build.cs", t + 60)
    _touch(proj_root / "Source" / "Mod" / "Other.cs", t + 70)               # plain .cs: not a layout input
    _touch(proj_root / "Source" / "Mod" / "notes.txt", t + 300)             # not compiled
    _touch(proj_root / "Source" / "Intermediate" / "Gen.h", t + 400)        # skipped dir
    _touch(proj_root / "Content" / "Stray.h", t + 500)                      # outside roots
    hits = [os.path.basename(p) for p in rb.sources_changed_since(t)]
    assert hits == ["P.h", "New.h", "Mod.Build.cs"]                         # newest first, no .cpp


def test_cpp_only_change_does_not_trigger_rerun(proj_root, spawns, clock):
    t = 1_000_000.0
    _touch(proj_root / "Source" / "Mod" / "Edited.cpp", t + 500)
    _touch(proj_root / "Plugins" / "Plug" / "Source" / "P.cpp", t + 500)
    assert rb.sources_changed_since(t) == []


def test_scan_slack_and_no_root(proj_root, monkeypatch):
    t = 1_000_000.0
    _touch(proj_root / "Source" / "A.h", t + 1)                             # inside the slack
    assert rb.sources_changed_since(t) == []
    monkeypatch.delenv("UAP_UPROJECT")
    assert rb.sources_changed_since(0.0) == []


def test_quiet_tree_runs_once(proj_root, spawns, clock, monkeypatch):
    monkeypatch.setattr(rb, "sources_changed_since", lambda since, limit=8: [])
    rb.request(P, agent="a1", task="x")
    fake = FakeRestart(clock)
    rb.serve(P, run=fake)
    assert len(fake.calls) == 1
    w = rb.wait(P, agent="a1", seconds=0)
    assert w["ok"] is True and w["result"] == "ok"


def test_header_edit_during_build_repeats_the_restart(proj_root, spawns, clock, monkeypatch):
    answers = [["Source/Janitor.h"], []]                                    # raced once, then quiet
    monkeypatch.setattr(rb, "sources_changed_since",
                        lambda since, limit=8: answers.pop(0))
    rb.request(P, agent="a1", task="x")
    fake = FakeRestart(clock, codes=(0, 0))
    rb.serve(P, run=fake)
    assert len(fake.calls) == 2                                             # full restart again
    run = _state()["runs"][-1]
    assert run["result"] == "ok" and run["stale_reruns"] == 1
    assert "STALE BUILD" in open(run["log"], encoding="utf-8").read()
    assert rb.wait(P, agent="a1", seconds=0)["result"] == "ok"


def test_edits_that_never_settle_fail_the_run(proj_root, spawns, clock, monkeypatch):
    monkeypatch.setattr(rb, "sources_changed_since", lambda since, limit=8: ["Source/Busy.h"])
    rb.request(P, agent="a1", task="x")
    fake = FakeRestart(clock, codes=(0,))
    rb.serve(P, run=fake)
    assert len(fake.calls) == rb.MAX_STALE_RERUNS + 1
    w = rb.wait(P, agent="a1", seconds=0)
    assert w["ok"] is False and w["result"] == "failed"
    assert "mix class layouts" in w["error"] and "Busy.h" in w["error"]


@pytest.mark.parametrize("code", [1, 3, 7])
def test_failed_or_deferred_exit_is_not_rescanned(proj_root, spawns, clock, monkeypatch, code):
    def boom(since, limit=8):
        raise AssertionError("must not scan after a restart that did not relaunch")
    monkeypatch.setattr(rb, "sources_changed_since", boom)
    rb.request(P, agent="a1", task="x")
    fake = FakeRestart(clock, codes=(code,))
    rb.serve(P, run=fake, max_deferrals=1)
    assert len(fake.calls) == 1


def test_slow_launch_exit_is_also_guarded(proj_root, spawns, clock, monkeypatch):
    answers = [["Source/A.h"], []]
    monkeypatch.setattr(rb, "sources_changed_since", lambda since, limit=8: answers.pop(0))
    rb.request(P, agent="a1", task="x")
    fake = FakeRestart(clock, codes=(6, 6))
    rb.serve(P, run=fake)
    assert len(fake.calls) == 2
