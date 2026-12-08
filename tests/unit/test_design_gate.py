import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _run(root: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(root)])
    assert result.exit_code == 0, result.output
    return result.output


def _import(root: Path, doc: dict[str, object]):
    path = root.parent / "doc.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return runner.invoke(app, ["import", "-f", str(path), "-C", str(root)])


def _gated(root: Path, key: str = "design_gate") -> None:
    _run(root, "spec", "add", "x", "--slug", "S")
    _run(
        root,
        "decision",
        "add",
        "Approve the design of S?",
        "--slug",
        "GATE",
        "--option",
        "approve|Approve|go",
        "--option",
        "change|Change it|revise",
        "--blocks",
        "S",
    )
    result = _import(root, {"spec": {"id": "S", "frontmatter": {key: "decision-GATE"}}})
    assert result.exit_code == 0, result.output


PLAN = {"spec": {"id": "S"}, "plans": [{"id": "S-P1", "title": "P1"}]}
TASKS = {"spec": {"id": "S"}, "tasks": [{"id": "S-T1", "title": "T1"}]}


@pytest.mark.parametrize("doc", [PLAN, TASKS])
def test_a_plan_under_an_open_design_gate_is_refused_naming_the_decision(
    estate: Path, doc: dict[str, object]
) -> None:
    _gated(estate)
    result = _import(estate, doc)
    assert result.exit_code != 0
    assert "decision-GATE" in result.output
    assert "is open" in result.output


def test_a_plan_under_a_gate_answered_approve_imports(estate: Path) -> None:
    _gated(estate)
    _run(estate, "decision", "answer", "decision-GATE", "--option", "approve")
    assert _import(estate, PLAN).exit_code == 0


def test_a_gate_answered_another_option_refuses_naming_it(estate: Path) -> None:
    _gated(estate)
    _run(estate, "decision", "answer", "decision-GATE", "--option", "change")
    result = _import(estate, PLAN)
    assert result.exit_code != 0
    assert "answered change" in result.output


def test_a_gate_with_a_custom_answer_refuses(estate: Path) -> None:
    _gated(estate)
    _run(estate, "decision", "answer", "decision-GATE", "--custom", "rework it")
    result = _import(estate, PLAN)
    assert result.exit_code != 0
    assert "answered with a custom answer" in result.output


def test_a_gate_naming_no_decision_refuses(estate: Path) -> None:
    _run(estate, "spec", "add", "x", "--slug", "S")
    _import(estate, {"spec": {"id": "S", "frontmatter": {"design_gate": "NOPE"}}})
    result = _import(estate, PLAN)
    assert result.exit_code != 0
    assert "NOPE" in result.output
    assert "does not exist" in result.output


def test_a_gate_naming_a_node_that_is_no_decision_refuses(estate: Path) -> None:
    _run(estate, "spec", "add", "x", "--slug", "S")
    _import(estate, {"spec": {"id": "S", "frontmatter": {"design_gate": "S"}}})
    result = _import(estate, PLAN)
    assert result.exit_code != 0
    assert "does not exist" in result.output


def test_a_spec_without_the_key_imports_as_before(estate: Path) -> None:
    _run(estate, "spec", "add", "x", "--slug", "S")
    assert _import(estate, PLAN).exit_code == 0


def test_the_spec_alone_imports_under_an_open_gate(estate: Path) -> None:
    _gated(estate)
    assert _import(estate, {"spec": {"id": "S", "title": "renamed"}}).exit_code == 0
