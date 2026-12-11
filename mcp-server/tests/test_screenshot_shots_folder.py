"""A relative `uap screenshot <file>` lands in <project>/Saved/AgentWork/shots/<agent>/ instead of
the process cwd (usually the project root), so loose PNGs stop becoming stray files
(ClickUp 17tm467dk6t). Absolute paths are unchanged."""
import os

from unreal_agent_player import cli


def test_relative_goes_to_shots_agent_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_editor_project_dir", lambda project: str(tmp_path))
    out = cli._screenshot_out_path("a.png", None, "agent-7")
    assert out == str(tmp_path / "Saved" / "AgentWork" / "shots" / "agent-7" / "a.png")
    assert os.path.isdir(os.path.dirname(out))


def test_relative_subfolder_is_kept_under_shots(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_editor_project_dir", lambda project: str(tmp_path))
    out = cli._screenshot_out_path(os.path.join("sub", "b.png"), None, "ag")
    assert out == str(tmp_path / "Saved" / "AgentWork" / "shots" / "ag" / "sub" / "b.png")


def test_absolute_path_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_editor_project_dir", lambda project: str(tmp_path / "proj"))
    target = str(tmp_path / "elsewhere" / "c.png")
    assert cli._screenshot_out_path(target, None, "ag") == target
    assert not (tmp_path / "proj").exists()


def test_tokenless_uses_shared_and_odd_chars_are_sanitised(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_editor_project_dir", lambda project: str(tmp_path))
    monkeypatch.delenv("UAP_AGENT_ID", raising=False)
    assert cli._screenshot_out_path("d.png", None, None).endswith(os.path.join("shots", "shared", "d.png"))
    assert os.path.join("shots", "a_b_c", "d.png") in cli._screenshot_out_path("d.png", None, "a/b:c")


def test_editor_dir_unknown_falls_back_to_cwd(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_editor_project_dir", lambda project: None)
    monkeypatch.chdir(tmp_path)
    assert cli._screenshot_out_path("e.png", None, "ag") == str(tmp_path / "e.png")
