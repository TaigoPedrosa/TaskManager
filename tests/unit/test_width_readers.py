from typer.testing import CliRunner

from taskmanager.cli.main import app


def test_the_overview_guide_names_the_width_keys() -> None:
    result = CliRunner().invoke(app, ["guide", "overview"])

    assert result.exit_code == 0, result.output
    assert "dispatch.slots" in result.output
    assert "dispatch.max_strong" in result.output
