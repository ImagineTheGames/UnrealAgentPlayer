"""Screenshots default to JPEG q85 at full resolution; --png keeps PNG (owner 2026-12-15)."""
import json
from pathlib import Path

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from unreal_agent_player import imaging  # noqa: E402
from unreal_agent_player.reporting.session import ReportSession  # noqa: E402


def _png(path: Path, w=320, h=200):
    im = Image.effect_noise((w, h), 60).convert("RGB")
    im.save(path, "PNG")


def _session(tmp_path):
    return ReportSession(task="t", project="SchoolsOut", run_dir=tmp_path / "run", quote="q",
                         requires_screenshot=False)


def test_resolve_target():
    assert imaging.resolve_target("a/x.png") == "a/x.jpg"
    assert imaging.resolve_target("a/x") == "a/x.jpg"
    assert imaging.resolve_target("a/x.jpeg") == "a/x.jpeg"
    assert imaging.resolve_target("a/x.png", png=True) == "a/x.png"
    assert imaging.resolve_target("a/x.jpg", png=True) == "a/x.png"


def test_finish_jpeg_full_res_smaller_and_removes_raw(tmp_path):
    raw = tmp_path / "x.raw.png"
    _png(raw)
    body = imaging.finish_jpeg({}, str(raw), str(tmp_path / "x.jpg"))
    assert not raw.exists()
    out = Path(body["path"])
    assert out.suffix == ".jpg" and body["format"] == "jpeg"
    with Image.open(out) as im:
        assert im.format == "JPEG" and im.size == (320, 200)
    assert body["bytes"] < body["png_bytes"]


def test_report_converts_png_to_jpg_by_default(tmp_path):
    src = tmp_path / "s.png"
    _png(src)
    s = _session(tmp_path)
    assert s.add_screenshot(str(src)) == "screenshots/000.jpg"
    data = json.loads((tmp_path / "run" / "data.json").read_text(encoding="utf-8"))
    assert data["screenshots"][0]["file"] == "screenshots/000.jpg"
    with Image.open(tmp_path / "run" / "screenshots" / "000.jpg") as im:
        assert im.format == "JPEG"


def test_report_keep_png_and_jpg_passthrough(tmp_path):
    png, jpg = tmp_path / "s.png", tmp_path / "t.jpg"
    _png(png)
    Image.new("RGB", (8, 8), (9, 9, 9)).save(jpg, "JPEG")
    s = _session(tmp_path)
    assert s.add_screenshot(str(png), keep_png=True) == "screenshots/000.png"
    assert s.add_screenshot(str(jpg)) == "screenshots/001.jpg"
