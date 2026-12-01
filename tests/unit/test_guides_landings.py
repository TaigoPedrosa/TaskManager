from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app

SKILLS = Path(__file__).resolve().parents[2] / "plugin/skills/plan"


def _guide() -> str:
    result = CliRunner().invoke(app, ["guide", "plan"])
    assert result.exit_code == 0
    return " ".join(result.output.split())


def _text(path: str) -> str:
    return " ".join((SKILLS / path).read_text(encoding="utf-8").split())


def test_the_guide_maps_the_chain_before_choosing_landings() -> None:
    text = _guide()
    assert text.count("Map the chain first, landings second.") == 1
    assert (
        "Every task sits in the dependency graph, its edges the code it calls and the files it "
        "edits after another task."
    ) in text
    assert (
        "A task in a chain that crosses plans takes `review`, `fix` and `merge: spec`, so what "
        "waits on it waits on it alone."
    ) in text
    assert "A task with no edge, or whose chain stays inside its plan, lands on its plan." in text
    assert (
        "A plan whose work must land as one reviewed unit keeps every task on its branch, and an "
        "edge into it waits on the whole plan."
    ) in text


def test_the_guide_no_longer_offers_two_ways() -> None:
    text = _guide()
    assert "Both shapes above make a plan a branch." not in text
    assert "the second keeps the plans" not in text


def test_the_skill_writes_the_graph_before_any_landing_flag() -> None:
    text = _text("SKILL.md")
    assert (
        "Write every task and its `depends_on` edges first, then set `merge`, `review` and `fix`"
        in text
    )
    assert "from each task's place in the graph (`tm guide plan` §4)" in text
    assert "Leave `review`, `fix` and `merge` at their defaults" not in text


def test_the_checklist_says_landings_follow_the_graph() -> None:
    text = _text("references/plan-checklist.md")
    assert "**Landings follow the graph, critical tasks marked.**" in text
    assert "Flags at their defaults" not in text
