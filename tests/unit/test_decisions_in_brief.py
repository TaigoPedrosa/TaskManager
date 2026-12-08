"""A brief and a claim carry each answered decision the node or an ancestor waited on."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import copied
from support.owned import owned_args
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.engine.decisions.model import (
    DecisionAnswer,
    DecisionData,
    DecisionOption,
    answered_decisions,
    write_decision,
)

TASK = "S1-P1-a"
runner = CliRunner()


def ok(root: Path, *args: str) -> Result:
    res = runner.invoke(app, [*owned_args(root, args), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    ok(root, "task", "update", TASK, "--repo", "core")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("decisions-in-brief", build, tmp_path / "estate")


def claim(root: Path) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", "agent", "--session", "s").stdout
    )
    return step


def raised(root: Path, question: str, *flags: str) -> str:
    ok(root, "decision", "add", question, "--option", "go|Go now|", "--raised-by", "S1", *flags)
    return json.loads(ok(root, "decision", "list", "--json").stdout)[-1]["id"]


def brief(root: Path) -> str:
    return ok(root, "render", TASK, "--view", "subagent").stdout


def test_a_claim_and_a_brief_carry_the_answer_the_node_waited_on(root: Path) -> None:
    decision = raised(root, "Ship the wave?", "--blocks", TASK)
    ok(
        root,
        "decision",
        "answer",
        decision,
        "--option",
        "go",
        "--note",
        "After the freeze.\nNot before.",
    )

    step = claim(root)

    assert step["decisions"] == [
        {
            "id": decision,
            "question": "Ship the wave?",
            "option": "go",
            "label": "Go now",
            "note": "After the freeze.\nNot before.",
            "stage": "claim",
        }
    ]
    text = brief(root)
    assert "### Decisions" in text
    assert f"- `{decision}`: Ship the wave?" in text
    assert "  Chosen `go`: Go now" in text
    assert "  > After the freeze.\n  > Not before." in text


def test_an_ancestors_decision_and_a_landing_one_reach_the_brief(root: Path) -> None:
    above = raised(root, "Which plan?", "--blocks", "S1-P1")
    landing = raised(root, "Land now?", "--blocks-landing", TASK)
    ok(root, "decision", "answer", above, "--custom", "The second", "--rationale", "Cheaper.")
    ok(root, "decision", "answer", landing, "--option", "go")

    decisions = {d["id"]: d for d in claim(root)["decisions"]}

    assert decisions[above]["label"] == "a custom answer"
    assert decisions[above]["note"] == "The second\n\nCheaper."
    assert decisions[landing]["stage"] == "landing"
    text = brief(root)
    assert f"- `{landing}` (landing): Land now?" in text
    assert "  Chosen `custom`: a custom answer" in text
    assert "  >" in text


def test_an_open_or_withdrawn_decision_is_not_listed(root: Path) -> None:
    raised(root, "Still open?", "--blocks", TASK)
    withdrawn = raised(root, "Dropped?", "--blocks", TASK)
    ok(root, "decision", "withdraw", withdrawn, "--reason", "no longer asked")

    assert "### Decisions" not in brief(root)


def test_a_blocked_claim_carries_no_decisions(root: Path) -> None:
    raised(root, "Hold?", "--blocks", TASK)

    res = runner.invoke(
        app, ["task", "start", TASK, "--agent", "agent", "--session", "s", "-C", str(root)]
    )

    assert res.exit_code == 3
    assert "decisions" not in res.stdout


def test_decision_get_prints_the_owners_note_and_rationale(root: Path) -> None:
    decision = raised(root, "Ship?")
    ok(
        root,
        "decision",
        "answer",
        decision,
        "--option",
        "go",
        "--note",
        "Friday.",
        "--rationale",
        "Calm.",
    )

    out = ok(root, "decision", "get", decision).stdout

    assert "Note: Friday." in out
    assert "Rationale: Calm." in out


def _decision(node_id: str, *, answered: bool = True, withdrawn: bool = False) -> Node:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    data = DecisionData(
        options=[DecisionOption(key="go", label="Go")],
        answer=DecisionAnswer(option="go", answered_by="owner", answered_at=now)
        if answered
        else None,
        withdrawn_at=now if withdrawn else None,
    )
    node = Node(id=node_id, kind=NodeKind.DECISION, title=f"Q {node_id}")
    write_decision(node, data)
    return node


def test_a_listing_skips_what_is_not_an_answered_decision_and_lists_each_once() -> None:
    nodes = {
        "d1": _decision("d1"),
        "open": _decision("open", answered=False),
        "gone": _decision("gone", withdrawn=True),
        "task": Node(id="task", kind=NodeKind.TASK, title="t"),
    }
    edges = {
        "a": [("d1", False), ("open", False), ("gone", False), ("task", False), ("none", False)],
        "b": [("d1", True)],
    }
    parents = {"a": "b", "b": "a"}

    found = answered_decisions("a", parents.get, lambda o: edges.get(o, []), nodes.get)

    assert [(d["id"], d["stage"]) for d in found] == [("d1", "claim")]
