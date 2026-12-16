import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifecycle_estate import add, gated, make_estate, stored
from support.owned import owned_args
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import NodeRelation
from taskmanager.core.status import Action, DecisionStatus, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.decisions.failed import open_stranded_decision
from taskmanager.engine.operations import OperationError
from taskmanager.web.app import create_app

OPTION = "go|Investigate it|why|investigate"


@pytest.fixture
def claims(tmp_path: Path) -> Claims:
    return make_estate(tmp_path, config=gated("api"))


def ask(claims: Claims, node_id: str) -> str:
    return claims.ops.add_decision("Go?", slug="d1", options=[OPTION], blocks=[node_id])


def depend(claims: Claims, dependent: str, dependency: str) -> None:
    claims.nodes.add_relation(
        NodeRelation(
            source_id=dependent, target_id=dependency, relation_type=RelationType.DEPENDS_ON
        )
    )


def test_an_investigate_answer_grants_a_failed_task_one_investigate_step(claims: Claims) -> None:
    add(
        claims,
        "T",
        status=Status.FAILED,
        review_cycles=3,
        merge_attempts=2,
        step_failures=3,
        investigations=1,
        verdict="no",
    )
    decision_id = ask(claims, "T")
    claims.ops.answer_decision(decision_id, option="go", text="the runner was down")
    node = stored(claims, "T")
    assert (node.status, node.resume_at) == (Status.FAILED, Status.READY)
    assert (node.review_cycles, node.merge_attempts, node.step_failures) == (0, 0, 0)
    assert (node.investigations, node.verdict) == (1, None)
    assert "the runner was down" in claims.nodes.get_section("T", "reopen").content
    assert claims.start("T", "investigator", "s1").action == Action.INVESTIGATE


def test_a_review_rejected_task_resumes_at_reviewed(claims: Claims) -> None:
    add(claims, "T", status=Status.FAILED, outcome=Outcome.REJECT, fix_for=Outcome.REJECT)
    claims.ops.answer_decision(ask(claims, "T"), option="go")
    assert stored(claims, "T").resume_at == Status.REVIEWED


def test_a_plan_whose_children_all_completed_resumes_at_implemented(claims: Claims) -> None:
    add(claims, "P", NodeKind.PLAN, status=Status.FAILED)
    add(claims, "T", parent="P", status=Status.DONE)
    claims.ops.answer_decision(ask(claims, "P"), option="go")
    assert stored(claims, "P").resume_at == Status.IMPLEMENTED


@pytest.mark.parametrize("plan", [Status.DEFERRED, Status.ABANDONED, Status.FAILED])
def test_a_task_under_a_set_aside_or_failed_plan_is_refused(claims: Claims, plan: Status) -> None:
    add(claims, "P", NodeKind.PLAN, status=plan)
    add(claims, "T", parent="P", status=Status.FAILED)
    decision_id = ask(claims, "T")
    with pytest.raises(OperationError, match="reopen P first"):
        claims.ops.answer_decision(decision_id, option="go")
    assert stored(claims, "T").resume_at is None
    assert stored(claims, decision_id).status == DecisionStatus.OPEN


def test_a_task_under_a_plan_in_a_step_is_refused(claims: Claims) -> None:
    add(claims, "P", NodeKind.PLAN, status=Status.REVIEWING, claimed_from=Status.IMPLEMENTED)
    add(claims, "T", parent="P", status=Status.FAILED)
    with pytest.raises(OperationError, match="is in a step"):
        claims.ops.answer_decision(ask(claims, "T"), option="go")


def test_another_open_decision_on_the_task_refuses_it(claims: Claims) -> None:
    add(claims, "T", status=Status.FAILED)
    decision_id = ask(claims, "T")
    claims.ops.add_decision("Budget?", slug="budget", blocks=["T"])
    with pytest.raises(OperationError, match="decision-budget is open"):
        claims.ops.answer_decision(decision_id, option="go")
    assert stored(claims, "T").resume_at is None


def test_a_task_that_is_not_failed_is_refused(claims: Claims) -> None:
    add(claims, "T", status=Status.READY)
    with pytest.raises(OperationError, match="only a FAILED node is investigated"):
        claims.ops.answer_decision(ask(claims, "T"), option="go")
    assert stored(claims, "T").status == Status.READY


def test_a_task_mid_step_is_refused(claims: Claims) -> None:
    add(claims, "T", status=Status.READY)
    claims.start("T", "agent", "s1")
    with pytest.raises(OperationError, match="while a step runs"):
        claims.ops.answer_decision(ask(claims, "T"), option="go")


def test_a_stranded_decision_whose_subject_is_back_in_play_is_withdrawn(claims: Claims) -> None:
    add(claims, "Y", status=Status.DEFERRED)
    add(claims, "T", status=Status.FAILED)
    depend(claims, "T", "Y")
    stranded = open_stranded_decision(claims.ops, "Y", Status.DEFERRED, ["T"])
    claims.nodes.save_node(stored(claims, "Y").model_copy(update={"status": Status.READY}))
    claims.ops.answer_decision(ask(claims, "T"), option="go")
    assert stored(claims, "T").resume_at == Status.READY
    assert stored(claims, stranded).status == DecisionStatus.WITHDRAWN


def test_the_answer_writes_one_ledger_row_the_events_view_words(claims: Claims) -> None:
    add(claims, "T", status=Status.FAILED)
    decision_id = ask(claims, "T")
    root = claims.root
    runner = CliRunner()
    answered = runner.invoke(
        app,
        [*owned_args(root, ["decision", "answer", decision_id, "--option", "go"]), "-C", str(root)],
    )
    assert answered.exit_code == 0, answered.output
    rows = claims.ops.ledger_repo.list_events(target_id="T", limit=10)
    investigated = [e for e in rows if e.command == "task investigate"]
    assert [e.payload for e in investigated] == [
        {"from": "FAILED", "to": "FAILED", "decision": decision_id}
    ]
    answer = claims.ops.ledger_repo.list_events(target_id=decision_id, limit=1)[0]
    assert answer.payload["affected"] == ["T"]
    with TestClient(create_app(root)) as client:
        events = client.get("/api/events").json()["events"]
    assert [e["title"] for e in events if e["cmd"] == "task investigate"] == [
        "Investigation granted"
    ]
    shown = runner.invoke(
        app, [*owned_args(root, ["decision", "get", decision_id, "--json"]), "-C", str(root)]
    )
    assert json.loads(shown.stdout)["decision"]["options"][0]["effect"] == "investigate"
