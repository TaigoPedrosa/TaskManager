"""The failed decision offers one investigate option and a custom answer that reopens, and the
sweep asks again after an owner decision of a failed node was answered with nothing done."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import copied, quick_tm  # noqa: F401
from lifecycle_estate import add, make_estate, stored
from support.owned import owned_args
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.failed_decision import FAILED_OPTION, failed_question
from taskmanager.core.status import Action, DecisionEffect, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.decisions import open_failed_decision

runner = CliRunner()
PLAN = "S1-P1"
NODE = f"{PLAN}-t"
CAUSE = "the runner the gate needs is down"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(
        root,
        *("task", "add", "t", "--plan", PLAN, "--slug", "t", "--repo", "core"),
        *("--set", 'declared_files=["t.py"]', "--no-review", "--no-fix"),
    )
    ok(root, "config", "set", "max_step_failures", "1")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    return copied("failed-decision-investigates", build, tmp_path / "estate")


def task(root: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", NODE, "--json").stdout)
    return doc


def start(root: Path) -> dict[str, Any]:
    res = ok(root, "task", "start", NODE, "--agent", "agent-a", "--session", "sess-1")
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return step


def stall(root: Path, action: str) -> None:
    assert start(root)["action"] == action
    ok(root, "task", "release", NODE)


def open_decisions(root: Path) -> list[dict[str, Any]]:
    listed = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    return [d for d in listed if d["title"] == failed_question(NODE)]


def fails_to_the_owner(root: Path, investigations: int) -> dict[str, Any]:
    ok(root, "config", "set", "max_investigations", str(investigations))
    stall(root, "implement")
    for _ in range(investigations):
        stall(root, "investigate")
    (decision,) = open_decisions(root)
    assert task(root)["status"] == "FAILED"
    return decision


def test_the_failed_decision_offers_investigate_and_a_custom_reopen(root: Path) -> None:
    decision = fails_to_the_owner(root, 1)

    shown = json.loads(ok(root, "decision", "get", decision["id"], "--json").stdout)["decision"]
    assert shown["options"] == [FAILED_OPTION | {"recommended": True}]
    assert (shown["raised_by"], shown["subject"]) == (NODE, NODE)
    assert (shown["allow_custom"], shown["custom_effect"]) == (True, DecisionEffect.REOPEN.value)
    context = ok(root, "section", "get", f"{decision['id']}:context").stdout
    assert "its investigation ended without closing" in context


def test_an_investigate_answer_grants_a_step_that_returns_the_task_to_ready(root: Path) -> None:
    decision = fails_to_the_owner(root, 1)

    ok(root, "decision", "answer", decision["id"], "--option", "investigate")
    assert start(root)["action"] == "investigate"
    ok(root, "section", "set", f"{NODE}:context", "--content", "the runner is back")
    ok(root, "task", "complete", NODE)

    doc = task(root)
    assert (doc["status"], doc["investigations"], doc["step_failures"]) == ("READY", 2, 0)
    assert (doc["review_cycles"], doc["merge_attempts"]) == (0, 0)


def test_with_no_investigations_allowed_the_first_failure_asks_and_an_answer_grants_one(
    root: Path,
) -> None:
    decision = fails_to_the_owner(root, 0)

    ok(root, "decision", "answer", decision["id"], "--option", "investigate")

    assert start(root)["action"] == "investigate"


def test_a_custom_answer_reopens_the_task_with_its_text(root: Path) -> None:
    decision = fails_to_the_owner(root, 1)

    ok(root, "decision", "answer", decision["id"], "--custom", "retry once the runner is back")

    assert task(root)["status"] == "READY"
    reopen = ok(root, "section", "get", f"{NODE}:reopen").stdout
    assert "retry once the runner is back" in reopen


def own_question_answered_custom(root: Path) -> str:
    ok(root, "config", "set", "max_investigations", "1")
    stall(root, "implement")
    step = start(root)
    assert step["action"] == "investigate"
    ok(
        root,
        *("task", "release", NODE, "--blocked", "--decision", "drop the acceptance line?"),
        *("--option", "drop|Drop it|the owner rules|none", "--recommend", "drop"),
        *("--agent", "agent-a", "--token", step["token"]),
    )
    (own,) = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    ok(root, "decision", "answer", own["id"], "--custom", "ask me later")
    return str(own["id"])


def test_a_custom_answer_to_an_investigations_question_is_asked_again_once(root: Path) -> None:
    own_question_answered_custom(root)
    assert task(root)["status"] == "FAILED" and open_decisions(root) == []

    ok(root, "run", "sweep")
    (asked,) = open_decisions(root)
    ok(root, "run", "sweep")

    assert [d["id"] for d in open_decisions(root)] == [asked["id"]]


def test_a_withdrawn_question_is_not_asked_again(root: Path) -> None:
    ok(root, "config", "set", "max_investigations", "1")
    stall(root, "implement")
    step = start(root)
    ok(
        root,
        *("task", "release", NODE, "--blocked", "--decision", "drop the acceptance line?"),
        *("--option", "drop|Drop it|the owner rules|none", "--recommend", "drop"),
        *("--agent", "agent-a", "--token", step["token"]),
    )
    (own,) = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    ok(root, "decision", "withdraw", own["id"])

    ok(root, "run", "sweep")

    assert open_decisions(root) == []


def test_a_task_granted_an_investigation_and_not_yet_claimed_is_not_asked_again(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1", status=Status.FAILED, investigations=1)
    decision = open_failed_decision(claims.ops, "T1", "its step failed", "")

    claims.ops.answer_decision(decision, option="investigate")
    claims.sweep()

    assert stored(claims, "T1").resume_at == Status.READY
    assert open_failed_ids(claims, "T1") == [decision]


def open_failed_ids(claims: Claims, node_id: str) -> list[str]:
    return [
        d.id
        for d in claims.nodes.list_nodes(NodeKind.DECISION)
        if d.title == failed_question(node_id)
    ]


def test_an_investigate_answer_on_a_review_rejected_task_resumes_at_the_reviewed_fix(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(
        claims,
        "T1",
        status=Status.FAILED,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        investigations=1,
        step_failures=3,
    )
    decision = open_failed_decision(claims.ops, "T1", "review rejected", "")

    claims.ops.answer_decision(decision, option="investigate")

    assert stored(claims, "T1").resume_at == Status.REVIEWED
    assert claims.start("T1", "investigator", "s1").action == Action.INVESTIGATE
