"""ClickUp 17tm466fyyp: GetLogsSince reports the true head and the retained floor, and a read that
scanned the whole ring returns the HEAD as its cursor, not the last matching record.

`_HeadRing` mirrors the updated FAgentLogCapture (Plugin/Source/UnrealAgentPlayerRuntime):
Serialize drops Verbose/VeryVerbose unless capture_verbose, and ReadSince reports floor/head and
returns head as the cursor unless MaxLines cut the scan short.
"""

import json

import pytest

from unreal_agent_player import cli

_V = {"NoLogging": 0, "Fatal": 1, "Error": 2, "Warning": 3,
      "Display": 4, "Log": 5, "Verbose": 6, "VeryVerbose": 7}


class _HeadRing:
    def __init__(self, capacity=4096, capture_verbose=False):
        self.capacity = capacity
        self.capture_verbose = capture_verbose
        self.entries = []
        self.next_cursor = 1

    def serialize(self, verbosity, category, message):
        if not self.capture_verbose and _V[verbosity] > _V["Log"]:
            return
        self.entries.append({"cursor": self.next_cursor, "timestamp": 0.0, "category": category,
                             "verbosity": verbosity, "message": message})
        self.next_cursor += 1
        self.entries = self.entries[-self.capacity:]

    def read_since(self, params):
        after, max_lines = int(params["AfterCursor"]), int(params["MaxLines"])
        cat = params.get("CategoryFilter") or ""
        floor = _V[params.get("MinVerbosity") or "Log"]
        out, cut = [], False
        for e in self.entries:
            if len(out) >= max_lines:
                cut = True
                break
            if e["cursor"] > after and (not cat or e["category"] == cat) and _V[e["verbosity"]] <= floor:
                out.append(e)
        head = self.next_cursor - 1
        cursor = out[-1]["cursor"] if (cut and out) else head
        return json.dumps({"cursor": cursor, "floor": self.entries[0]["cursor"] if self.entries else 0,
                           "head": head, "lines": out})


def _wire(monkeypatch, ring):
    seen = []

    def fake(func, params, project=None):
        seen.append(func)
        if func == "GetLogCursor":
            return ring.next_cursor - 1
        if func == "GetLogsSince":
            return ring.read_since(params)
        raise AssertionError(func)

    monkeypatch.setattr(cli, "_rc_call", fake)
    return seen


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_ring_drops_verbose_by_default_and_keeps_it_when_asked():
    for flag, kept in ((False, 1), (True, 3)):
        ring = _HeadRing(capture_verbose=flag)
        ring.serialize("Log", "LogTemp", "a")
        ring.serialize("Verbose", "LogTemp", "b")
        ring.serialize("VeryVerbose", "LogTemp", "c")
        assert len(ring.entries) == kept


def test_filtered_read_returns_head_so_chained_reads_do_not_overlap(monkeypatch, capsys):
    ring = _HeadRing()
    ring.serialize("Error", "LogA", "early error")
    for i in range(50):
        ring.serialize("Log", "LogTemp", f"noise {i}")
    _wire(monkeypatch, ring)
    assert cli.main(["log", "since", "0", "--verbosity", "Error"]) == 0
    first = _out(capsys)
    assert first["count"] == 1
    assert first["cursor"] == 51                # head, not the matching record (1)
    assert cli.main(["log", "since", str(first["cursor"]), "--verbosity", "Error"]) == 0
    assert _out(capsys)["scanned"] == 0


def test_floor_and_head_replace_the_extra_probe_call(monkeypatch, capsys):
    ring = _HeadRing(capacity=256)
    for i in range(1, 1001):
        ring.serialize("Log", "LogTemp", f"line {i}")
    ring.serialize("Error", "LogA", "late error")
    seen = _wire(monkeypatch, ring)
    assert cli.main(["log", "since", "10", "--verbosity", "Error"]) == 0
    body = _out(capsys)
    assert body["dropped"] == ring.entries[0]["cursor"] - 11   # floor 747 -> 736 evicted past 10
    assert body["oldest_cursor"] == ring.entries[0]["cursor"]
    assert seen.count("GetLogsSince") == 1      # no unfiltered MaxLines=1 probe


def test_stale_cursor_still_flagged_without_extra_call(monkeypatch, capsys):
    ring = _HeadRing()
    for i in range(5):
        ring.serialize("Log", "LogTemp", f"line {i}")
    seen = _wire(monkeypatch, ring)
    assert cli.main(["log", "since", "99"]) == 0
    body = _out(capsys)
    assert body["stale_cursor"] is True and body["head_cursor"] == 5
    assert "GetLogCursor" not in seen
