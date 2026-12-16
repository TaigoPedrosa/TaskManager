from pathlib import Path

import pytest
from import_seed import seed_import
from test_decision_effects import Kit
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import DecisionEffect, DecisionStatus, Status
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.decisions.failed import (
    is_stranded,
    open_stranded_decision,
    withdraw_moot_stranded,
)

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


def _two_plans(estate: Path) -> None:
    seed_import(
        estate,
        {
            "spec": {"id": "S", "title": "S"},
            "plans": [
                {"id": "S-P", "title": "P", "tasks": [_task("S-P-a"), _task("S-P-b")]},
                {
                    "id": "S-Q",
                    "title": "Q",
                    "tasks": [_task("S-Q-x", "S-P-a"), _task("S-Q-y", "S-P-b")],
                },
            ],
        },
    )


def _stranded_ids(kit: Kit, status: DecisionStatus = DecisionStatus.OPEN) -> list[str]:
    return [
        d.id
        for d in kit.nodes.list_nodes(NodeKind.DECISION)
        if is_stranded(read_decision(d)) and d.status == status
    ]


def test_deferring_a_plan_opens_one_decision_over_its_tasks_dependents(
    estate: Path, kit: Kit
) -> None:
    _two_plans(estate)
    tm(estate, "task", "defer", "S-P", "--note", "later")
    opened = _stranded_ids(kit)
    assert len(opened) == 1
    data = read_decision(kit.node(opened[0]))
    assert kit.node(opened[0]).title == (
        "S-P was DEFERRED: drop the edge, defer, or abandon the dependents?"
    )
    assert [(o.key, o.label, o.description, o.effect) for o in data.options] == [
        (
            "drop_edge",
            "Drop the edge",
            "Each dependent stops waiting on S-P and anything under it.",
            DecisionEffect.DROP_EDGE,
        ),
        (
            "defer",
            "Defer the dependents",
            "each dependent and every node that waits on one",
            DecisionEffect.DEFER_WITH_DEPENDENTS,
        ),
        (
            "abandon",
            "Abandon the dependents",
            "each dependent and every node that waits on one",
            DecisionEffect.ABANDON_WITH_DEPENDENTS,
        ),
    ]
    assert kit.nodes.get_blocked_by(opened[0]) == ["S-Q-x", "S-Q-y"]
    assert kit.section(opened[0], "context") == "Sets aside 2 tasks now: S-Q-x, S-Q-y"
    tm(estate, "decision", "answer", opened[0], "--option", "drop_edge")
    for task in ("S-Q-x", "S-Q-y"):
        assert kit.nodes.get_dependencies(task) == [opened[0]]


def test_a_decision_stays_until_its_node_is_reopened_and_then_is_withdrawn(
    estate: Path, kit: Kit
) -> None:
    _two_plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    (decision_id,) = _stranded_ids(kit)
    tm(estate, "task", "defer", "S-Q-x", "--note", "later")
    assert _stranded_ids(kit) == [decision_id]
    tm(estate, "task", "reopen", "S-P-a", "--note", "back")
    assert _stranded_ids(kit) == []
    assert read_decision(kit.node(decision_id)).withdrawn_reason == "S-P-a is READY again"
    tm(estate, "task", "reopen", "S-Q-x", "--note", "back")
    assert kit.node("S-Q-x").status == Status.READY


def test_reopening_a_dependent_is_not_refused_by_a_decision_about_a_node_that_is_back(
    estate: Path, kit: Kit
) -> None:
    _two_plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    tm(estate, "task", "defer", "S-Q-x", "--note", "later")
    kit.nodes.save_node(kit.node("S-P-a").model_copy(update={"status": Status.READY}))
    tm(estate, "task", "reopen", "S-Q-x", "--note", "back")
    assert kit.node("S-Q-x").status == Status.READY


def test_deferring_a_plans_last_open_task_by_command_leaves_the_plans_decision(
    estate: Path, kit: Kit
) -> None:
    _two_plans(estate)
    tm(estate, "task", "defer", "S-P-a", "--note", "later")
    tm(estate, "task", "defer", "S-P-b", "--note", "later")
    assert kit.node("S-P").status == Status.DEFERRED
    (open_id,) = _stranded_ids(kit)
    assert read_decision(kit.node(open_id)).subject == "S-P"
    assert kit.nodes.get_blocked_by(open_id) == ["S-Q-x", "S-Q-y"]
    covered = _stranded_ids(kit, DecisionStatus.WITHDRAWN)
    assert {read_decision(kit.node(d)).withdrawn_reason for d in covered} == {
        "covered by S-P's decision"
    }
    assert len(covered) == 2


def test_an_answer_with_the_defer_effect_sets_aside_two_levels_and_opens_nothing_more(
    kit: Kit,
) -> None:
    kit.add("X", status=Status.DEFERRED)
    kit.add("Y", status=Status.READY)
    kit.add("Z", status=Status.READY)
    kit.depend("Y", "X")
    kit.depend("Z", "Y")
    decision_id = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    kit.ops.answer_decision(decision_id, option="defer")
    assert (kit.node("Y").status, kit.node("Z").status) == (Status.DEFERRED, Status.DEFERRED)
    assert _stranded_ids(kit) == []


def test_an_answer_with_the_abandon_effect_abandons_two_levels(kit: Kit) -> None:
    kit.add("X", status=Status.DEFERRED)
    kit.add("Y", status=Status.READY)
    kit.add("Z", status=Status.READY)
    kit.depend("Y", "X")
    kit.depend("Z", "Y")
    decision_id = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    kit.ops.answer_decision(decision_id, option="abandon")
    assert (kit.node("Y").status, kit.node("Z").status) == (Status.ABANDONED, Status.ABANDONED)


def test_a_plain_abandon_effect_on_a_node_with_a_dependent_opens_a_decision(kit: Kit) -> None:
    kit.add("T", status=Status.READY)
    kit.add("W", status=Status.READY)
    kit.depend("W", "T")
    asked = kit.ops.add_decision("Drop T?", slug="d1", options=["y|Yes|why|abandon"], blocks=["T"])
    kit.ops.answer_decision(asked, option="y")
    assert len(_stranded_ids(kit)) == 1


def test_the_context_quotes_the_custom_answer_it_was_raised_after(kit: Kit) -> None:
    kit.add("X", status=Status.DEFERRED)
    kit.add("Y", status=Status.READY)
    kit.depend("Y", "X")
    first = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    kit.ops.answer_decision(first, text="wait a week")
    again = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"], answered=kit.node(first))
    assert f'{first} was answered "wait a week" with nothing done' in kit.section(again, "context")


def test_a_reopen_effect_withdraws_the_decision_of_the_node_it_brings_back(kit: Kit) -> None:
    kit.add("X", status=Status.DEFERRED)
    kit.add("Y", status=Status.READY)
    kit.depend("Y", "X")
    stranded = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    asked = kit.ops.add_decision("Back?", slug="d1", options=["y|Yes|why|reopen"], blocks=["X"])
    kit.ops.answer_decision(asked, option="y")
    assert kit.node(stranded).status == DecisionStatus.WITHDRAWN
    assert read_decision(kit.node(stranded)).withdrawn_reason == "X is READY again"


def test_a_reopen_effect_on_a_dependent_is_not_refused_by_a_decision_whose_subject_is_back(
    kit: Kit,
) -> None:
    kit.add("X", status=Status.READY)
    kit.add("Y", status=Status.DEFERRED)
    kit.depend("Y", "X")
    open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    asked = kit.ops.add_decision("Back?", slug="d1", options=["y|Yes|why|reopen"], blocks=["Y"])
    kit.ops.answer_decision(asked, option="y")
    assert kit.node("Y").status == Status.READY


def test_a_decision_raised_by_another_node_is_never_withdrawn_as_moot(kit: Kit) -> None:
    kit.add("X", status=Status.READY)
    kit.add("Y", status=Status.READY)
    kit.depend("Y", "X")
    decision_id = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    node = kit.node(decision_id)
    data = read_decision(node)
    data.raised_by = "Y"
    node.frontmatter["decision"] = data.model_dump(mode="json")
    kit.nodes.save_node(node)
    assert withdraw_moot_stranded(kit.ops) == []


def test_a_decision_about_a_deleted_node_is_withdrawn_as_gone(kit: Kit) -> None:
    kit.add("X", status=Status.DEFERRED)
    kit.add("Y", status=Status.READY)
    kit.depend("Y", "X")
    decision_id = open_stranded_decision(kit.ops, "X", Status.DEFERRED, ["Y"])
    with kit.nodes.db.get_state_connection() as conn:
        conn.execute("DELETE FROM nodes WHERE id = ?", ("X",))
        kit.nodes.db.spec_commit(conn)
    assert withdraw_moot_stranded(kit.ops) == [decision_id]
    assert read_decision(kit.node(decision_id)).withdrawn_reason == "X is gone"


def test_deferring_a_plans_last_open_task_leaves_one_decision_about_the_plan(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("T", parent="P", status=Status.READY)
    kit.add("W", status=Status.READY)
    kit.depend("W", "T")
    asked = kit.ops.add_decision("Drop T?", slug="d1", options=["y|Yes|why|defer"], blocks=["T"])
    kit.ops.answer_decision(asked, option="y")
    assert kit.node("P").status == Status.DEFERRED
    open_ids = _stranded_ids(kit)
    assert [read_decision(kit.node(d)).subject for d in open_ids] == ["P"]
    assert kit.nodes.get_blocked_by(open_ids[0]) == ["W"]


def test_a_drop_edge_answer_removes_edges_to_the_subjects_descendants(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.DEFERRED)
    kit.add("T", parent="P", status=Status.DEFERRED)
    kit.add("W", status=Status.READY)
    kit.depend("W", "T")
    decision_id = open_stranded_decision(kit.ops, "P", Status.DEFERRED, ["W"])
    assert read_decision(kit.node(decision_id)).options[0].effect == DecisionEffect.DROP_EDGE
    kit.ops.answer_decision(decision_id, option="drop_edge")
    assert kit.nodes.get_dependencies("W") == [decision_id]
