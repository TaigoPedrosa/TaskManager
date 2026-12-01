from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

SKILL = Path(__file__).resolve().parents[2] / "plugin/skills/dispatcher/SKILL.md"
EVERY = "Every question to the owner is a decision, whether or not it holds work"
REPORT = "A status report names each open decision by id with its recommendation and asks nothing in prose."


def _guide(role: str) -> str:
    result = CliRunner().invoke(app, ["guide", role])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def test_the_dispatch_guide_makes_every_owner_question_a_decision() -> None:
    text = _guide("dispatch")
    assert EVERY in text
    assert "--raised-by <session>" in text
    assert REPORT in text
    assert "question that holds work" not in text


def test_the_dispatcher_skill_makes_every_owner_question_a_decision() -> None:
    text = " ".join(SKILL.read_text(encoding="utf-8").split())
    assert EVERY in text
    assert REPORT in text
    assert "question that holds work" not in text


def test_the_dispatcher_skill_raises_a_permission_request_as_a_decision() -> None:
    text = " ".join(SKILL.read_text(encoding="utf-8").split())
    assert "raise it as a decision" in text
    assert "ask the user for it as a question" not in text


def test_intake_leaves_no_question_in_chat() -> None:
    text = _guide("intake")
    assert "Never leave a question in chat; it is `tm decision add`." in text
    assert "None ends as a chat message." in text
    assert "that holds work" not in text


def test_overview_sends_every_agent_s_question_through_a_decision() -> None:
    text = _guide("overview")
    assert "an implementer, reviewer or fixer included" in text
    assert "`tm decision add --raised-by <agent>`" in text
    assert "release --blocked --decision" in text
    assert "a closing report carries no question" in text


@pytest.mark.parametrize("role", ["dispatch", "intake", "overview"])
def test_no_guide_limits_the_decision_rule_to_questions_that_hold_work(role: str) -> None:
    assert "question that holds work" not in _guide(role)
