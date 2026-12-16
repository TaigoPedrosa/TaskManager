import logging
from pathlib import Path
from typing import Any

import pytest
from import_seed import seed_import
from test_decision_effects import Kit
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import DecisionStatus, Status
from taskmanager.engine.claims import sweep as sweep_module
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.decisions.failed import is_stranded
from taskmanager.engine.operations import OperationError

runner = CliRunner()


@pytest.fixture
def kit(estate: Path) -> Kit:
    return Kit(estate)


def tm(estate: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _task(task_id: str, *waits_on: str) -> dict[str, object]:
    return {"id": task_id, "title": task_id, "status": "READY", "depends_on": list(waits_on)}


def _plans(estate: Path) -> None:
    seed_import(
        estate,
        {
            "spec": {"id": "S", "title": "S"},
            "plans": [
                {"id": "S-P", "title": "P", "tasks": [_task("S-P-a"), _task("S-P-b")]},
                {"id": "S-Q", "title": "Q", "tasks": [_task("S-Q-x", "S-P-a"), _task("S-Q-z")]},
            ],
        },
    )


def _stranded(kit: Kit, subject: str | None = None) -> list[str]:
    return [
        d.id
        for d in kit.nodes.list_nodes(NodeKind.DECISION)
        if is_stranded(data := read_decision(d)) and (subject is None or data.subject == subject)
    ]


def _open_stranded(kit: Kit, subject: str) -> list[str]:
    return [d for d in _stranded(kit, subject) if kit.node(d).status == DecisionStatus.OPEN]


def test_a_custom_answer_is_asked_again_once_with_the_answer_quoted(estate: Path, kit: Kit) -> None:
    _plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    (first,) = _open_stranded(kit, "S-P-a")
    tm(estate, "decision", "answer", first, "--custom", "wait a week")
    tm(estate, "run", "sweep")
    (again,) = _open_stranded(kit, "S-P-a")
    assert again != first
    assert f'{first} was answered "wait a week" with nothing done' in kit.section(again, "context")
    assert kit.nodes.get_blocked_by(again) == ["S-Q-x"]
    tm(estate, "run", "sweep")
    assert _stranded(kit, "S-P-a") == [first, again]


def test_a_withdrawn_decision_about_a_node_that_stays_deferred_is_raised_again(
    estate: Path, kit: Kit
) -> None:
    _plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    (first,) = _open_stranded(kit, "S-P-a")
    kit.ops.withdraw_decision(first, "mistaken")
    tm(estate, "run", "sweep")
    (again,) = _open_stranded(kit, "S-P-a")
    assert again != first
    assert "was answered" not in kit.section(again, "context")


def test_a_new_edge_to_a_deferred_node_is_blocked_by_a_decision_after_a_sweep(
    estate: Path, kit: Kit
) -> None:
    _plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    (first,) = _open_stranded(kit, "S-P-a")
    tm(estate, "task", "depends", "S-Q-z", "--add", "S-P-a")
    tm(estate, "run", "sweep")
    opened = _open_stranded(kit, "S-P-a")
    assert opened[0] == first
    assert len(opened) == 2
    assert kit.nodes.get_blocked_by(opened[1]) == ["S-Q-z"]


def test_a_dependent_of_a_child_of_a_deferred_plan_is_covered_by_the_plans_decision(
    estate: Path, kit: Kit
) -> None:
    _plans(estate)
    tm(estate, "task", "defer", "S-P", "--note", "later")
    kit.nodes.save_node(kit.node("S-P-a").model_copy(update={"status": Status.DEFERRED}))
    tm(estate, "run", "sweep")
    assert [read_decision(kit.node(d)).subject for d in _open_stranded(kit, "S-P")] == ["S-P"]
    assert _stranded(kit, "S-P-a") == []
    assert _stranded(kit) == _open_stranded(kit, "S-P")


def test_a_dependent_that_is_itself_deferred_gets_no_decision(estate: Path, kit: Kit) -> None:
    _plans(estate)
    kit.nodes.save_node(kit.node("S-P-a").model_copy(update={"status": Status.DEFERRED}))
    kit.nodes.save_node(kit.node("S-Q-x").model_copy(update={"status": Status.DEFERRED}))
    tm(estate, "run", "sweep")
    assert _stranded(kit) == []


def test_a_decision_whose_subject_is_back_in_play_is_withdrawn(estate: Path, kit: Kit) -> None:
    _plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    (opened,) = _open_stranded(kit, "S-P-a")
    kit.nodes.save_node(kit.node("S-P-a").model_copy(update={"status": Status.READY}))
    tm(estate, "run", "sweep")
    assert kit.node(opened).status == DecisionStatus.WITHDRAWN
    assert _open_stranded(kit, "S-P-a") == []


def test_a_raise_the_sweep_cannot_make_is_logged_and_the_next_node_is_still_asked(
    estate: Path, kit: Kit, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for subject, waiter in (("X1", "Y1"), ("X2", "Y2")):
        kit.add(subject, status=Status.DEFERRED)
        kit.add(waiter, status=Status.READY)
        kit.depend(waiter, subject)
    real = sweep_module.open_stranded_decision
    asked: list[str] = []

    def refuse_once(*args: Any, **kwargs: Any) -> str:
        asked.append(args[1])
        if len(asked) == 1:
            raise OperationError("refused")
        return real(*args, **kwargs)

    monkeypatch.setattr(sweep_module, "open_stranded_decision", refuse_once)
    with caplog.at_level(logging.WARNING):
        tm(estate, "run", "sweep")
    assert sorted(asked) == ["X1", "X2"]
    assert "refused" in caplog.text
    assert len(_open_stranded(kit, asked[1])) == 1
