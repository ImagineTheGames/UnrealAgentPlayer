"""`uap help` says a read-ui hit does not mean drawn (17tm466fdp7)."""

from unreal_agent_player import cli


def test_help_warns_read_ui_hit_is_not_drawn(capsys):
    try:
        cli.main(["help", "read-ui"])
    except SystemExit:
        pass
    text = capsys.readouterr().out
    assert "that it is drawn" in text and "Collapsed/Hidden parent" in text and "uap screenshot" in text
