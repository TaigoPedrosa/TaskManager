"""`tm guide plan` tells the planner a task's range passes the suite alone."""

from typer.testing import CliRunner

from taskmanager.cli.main import app


def test_plan_guide_says_a_tasks_range_passes_the_whole_suite_on_its_own() -> None:
    result = CliRunner().invoke(app, ["guide", "plan"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "A task's range passes the whole suite on its own" in text
    assert "an enum member and its paths, a stored field and its readers" in text
    assert "land in the same task" in text
