"""`uap help xr`: the VR-hands topic and its worked example."""
import shlex

from unreal_agent_player import cli


def _help_xr(capsys):
    assert cli.main(["help", "xr"]) == 0
    return capsys.readouterr().out


def test_help_xr_prints_the_vr_hands_section_only(capsys):
    out = _help_xr(capsys)
    assert out.startswith("VR HANDS")
    assert "Worked example" in out
    assert "InjectXRControllerPose" in out and "XR_POSE_NO_EFFECT" in out
    assert "MOUSE (a captured viewport" not in out


def test_every_worked_example_line_parses(capsys):
    out = _help_xr(capsys)
    example = out.split("Worked example", 1)[1]
    lines = [ln.split("#", 1)[0].strip() for ln in example.splitlines()]
    commands = [ln for ln in lines if ln.startswith("uap xr ")]
    assert len(commands) == 5
    for command in commands:
        argv = shlex.split(command.replace("<tok>", "tok"))[1:]
        cli.build_parser().parse_args(argv)


def test_input_topic_still_includes_vr_hands(capsys):
    assert cli.main(["help", "input"]) == 0
    assert "VR HANDS" in capsys.readouterr().out


def test_index_lists_the_topic(capsys):
    assert cli.main(["help"]) == 0
    assert " xr," in capsys.readouterr().out
