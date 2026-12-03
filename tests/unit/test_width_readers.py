from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app

ROOT = Path(__file__).resolve().parents[2]
RETIRED = ("--" + "slots", "--" + "max-strong", "maxStrong", "tick_budget")


def readers() -> list[Path]:
    return [
        *sorted((ROOT / "src" / "taskmanager" / "guides").glob("*.md")),
        *sorted((ROOT / "plugin" / "skills").rglob("SKILL.md")),
        ROOT / "README.md",
    ]


def test_no_guide_skill_or_readme_names_a_retired_width() -> None:
    hits = [
        f"{path.relative_to(ROOT)}:{number}: {token}"
        for path in readers()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        for token in RETIRED
        if token in line
    ]

    assert hits == []


def test_the_overview_guide_names_the_width_keys() -> None:
    result = CliRunner().invoke(app, ["guide", "overview"])

    assert result.exit_code == 0, result.output
    assert "dispatch.slots" in result.output
    assert "dispatch.max_strong" in result.output
