from typer.testing import CliRunner

from spotify_bot.cli import app


def test_help():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output


def test_all_commands_are_registered():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in (
        "run",
        "auth",
        "poll",
        "scan",
        "coverage",
        "backfill",
        "render",
        "publish",
        "doctor",
        "backup",
    ):
        assert command in result.output
