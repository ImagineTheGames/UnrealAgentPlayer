from unreal_agent_player.cli import _parse_perf, _parse_rhi
from unreal_agent_player.tools.perf import _parse_rhi as _tool_parse_rhi

_OK = "Draw calls: 412\nPrimitives: 98123\nGPUs: 1\nRHI: D3D12\nPlatform: Windows\nFrame: 9001"
_NA = ("Draw calls: unavailable\nPrimitives: unavailable\nRHI: D3D12\nPlatform: Windows\nFrame: 9\n"
       "Reason: RHI draw counters not compiled in (HAS_GPU_STATS=0)")


def test_parse_rhi_available():
    r = _parse_rhi(_OK)
    assert r["available"] is True
    assert (r["draw_calls"], r["primitives"], r["gpus"], r["frame"]) == (412, 98123, 1, 9001)
    assert r["rhi"] == "D3D12" and r["platform"] == "Windows"


def test_parse_rhi_unavailable_is_none_never_zero():
    r = _parse_rhi(_NA)
    assert r["available"] is False
    assert r["draw_calls"] is None and r["primitives"] is None
    assert "not compiled in" in r["reason"]


def test_parse_rhi_old_plugin_empty_text():
    r = _parse_rhi("")
    assert r["available"] is False and r["draw_calls"] is None
    assert "rebuild" in r["reason"]


def test_parse_perf_includes_rhi_and_marks_unavailable():
    p = _parse_perf("Frame: 11.20 ms", "FPS: 60.0", _OK)
    assert p["draw_calls"] == 412 and p["primitives"] == 98123 and p["fps"] == 60.0
    q = _parse_perf("Frame: 11.20 ms", "FPS: 60.0", _NA)
    assert q["draw_calls"] == "unavailable" and q["primitives"] == "unavailable"
    assert "draw_calls" not in _parse_perf("Frame: 11.20 ms", "FPS: 60.0")


def test_tool_parse_rhi():
    assert _tool_parse_rhi(_OK) == {"draw_calls": 412, "primitives": 98123}
    assert _tool_parse_rhi(_NA) == {"draw_calls": "unavailable", "primitives": "unavailable"}
