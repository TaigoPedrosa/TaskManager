from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app

REPO = Path(__file__).resolve().parents[2]
SKILLS = REPO / "plugin/skills"
FILES = [
    SKILLS / "plan/SKILL.md",
    SKILLS / "plan/references/plan-checklist.md",
    SKILLS / "design/references/design-sections.md",
]


def _guide() -> str:
    result = CliRunner().invoke(app, ["guide", "plan"])
    assert result.exit_code == 0
    return " ".join(result.output.split())


def _skill(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_the_guide_says_a_plan_is_a_branch_once() -> None:
    text = _guide()
    assert text.count("A plan is a branch.") == 1
    assert "so an edge to a task in another plan waits like an edge on that plan" in text
    assert "Cut a second plan only where its work must land or be reviewed on its own." in text


def test_the_guide_defines_an_edge() -> None:
    text = _guide()
    assert "An edge is code this task calls, or a file it edits after another task." in text
    assert "depends on the owner of the type, not on everything that produces it." in text


def test_tests_go_in_the_plan_of_the_code_they_cover() -> None:
    assert "never a plan of its own" in _guide()
    assert "never a plan of its own" in _skill(FILES[0])
    assert "Tests sit with their implementation." in _skill(FILES[1])


def test_the_plan_skill_cites_the_branch_rule_and_reports_the_graph() -> None:
    text = _skill(FILES[0])
    assert "and it is a branch (`tm guide plan` §4)" in text
    assert "the graph's depth and the tasks ready at each level, as `tm import` prints them" in text
    assert "a chain that no shared file or call explains is a defect" in text
    assert "The graph's shape is read." in _skill(FILES[1])


def test_design_leaves_plans_to_the_plan_stage() -> None:
    text = _skill(FILES[2])
    assert "the order the plans build in" not in text
    assert "contracts between them with their owners" in text


def test_nothing_still_names_a_tests_plan() -> None:
    for text in [_guide(), *(_skill(f) for f in FILES)]:
        assert "<SPEC>-TESTS" not in text
        assert "the order the plans build in" not in text
