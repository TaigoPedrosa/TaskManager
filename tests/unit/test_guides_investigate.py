"""The investigate guide tells an agent its limits, and no guide says every failure goes to the owner."""

import re
from importlib.resources import files
from pathlib import Path

import pytest
from test_guides import _assert_command_exists, _tm_commands
from typer.testing import CliRunner

from taskmanager.cli.main import app

SKILL = Path(__file__).resolve().parents[2] / "plugin" / "skills" / "dispatcher" / "SKILL.md"
SAYS_INVESTIGATED = ("tm investigates", "failed decision", "owner's")
FAILED_ALWAYS_DECIDES = re.compile(
    r"Entering `FAILED` opens a decision|`FAILED` with a decision|`FAILED`,? and tm opens a decision"
    r"|`FAILED` and opens a decision"
)


def _rendered(topic: str) -> str:
    result = CliRunner().invoke(app, ["guide", topic])
    assert result.exit_code == 0, result.output
    return result.output


def _guide_file(topic: str) -> str:
    return str(files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8"))


def test_the_investigate_guide_lists_what_to_read_change_and_never_do() -> None:
    text = _rendered("investigate")
    for needed in (
        "tm task get",
        "tm finding list",
        "tm note list",
        "tm audit list",
        "tm render <node-id> --view subagent",
        "tm section set",
        "tm task add",
        "tm task update <node-id> --models",
        "--superseded-by",
        "tm note add",
        "tm task complete <node-id>",
        "tm task release <node-id> --agent <name> --token <token> --blocked --decision",
        "Never edit code",
        "Never drop or weaken an acceptance line or a ruling",
        "abandon or defer",
        "On a spec or a plan, add and split no children",
    ):
        assert needed in text, needed


@pytest.mark.parametrize("command", _tm_commands(_guide_file("investigate")))
def test_every_command_the_investigate_guide_names_is_real(command: str) -> None:
    _assert_command_exists("investigate.md", command)
    tokens = command.split()
    words = [t for t in tokens[1:] if not t.startswith(("-", "<", '"'))][:2]
    result = CliRunner().invoke(app, [*words, "--help"])
    assert result.exit_code == 0, f"{command}: {result.output}"


@pytest.mark.parametrize("topic", ["dispatch", "overview", "review", "fix"])
def test_a_guide_says_a_first_failure_is_investigated_and_the_failed_decision_is_the_owners(
    topic: str,
) -> None:
    text = _rendered(topic)
    assert [p for p in SAYS_INVESTIGATED if p not in text] == []


def test_the_dispatcher_skill_says_the_same() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert [p for p in SAYS_INVESTIGATED if p not in text] == []
    assert "never answers" in text


def test_dispatch_names_the_cap_on_investigations() -> None:
    assert "max_investigations" in _rendered("dispatch")


@pytest.mark.parametrize("topic", ["dispatch", "overview", "review", "fix", "investigate"])
def test_no_guide_says_every_failure_opens_a_decision(topic: str) -> None:
    assert FAILED_ALWAYS_DECIDES.findall(_rendered(topic)) == []
    assert not FAILED_ALWAYS_DECIDES.search(SKILL.read_text(encoding="utf-8"))
