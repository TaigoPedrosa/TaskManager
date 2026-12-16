import json
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, make_estate, stored, unsynced  # noqa: F401
from support.owned import tok

from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import LifecycleError
from taskmanager.core.models import Lease, Node
from taskmanager.core.status import Action, DecisionEffect, DecisionStatus, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.decisions import open_failed_decision
from taskmanager.engine.discovery import discover
from taskmanager.engine.operations import OperationError
from taskmanager.engine.selection.candidates import OWNERS_FAILED

pytestmark = pytest.mark.usefixtures("unsynced")


def estate(tmp_path: Path) -> Claims:
    claims = make_estate(tmp_path)
    add(claims, "T1", files=["a.py"])
    return claims


def refuse(claims: Claims, monkeypatch: pytest.MonkeyPatch, *, times: int | None = None) -> None:
    real = claims._begin
    left = [times]

    def boom(*args: Any) -> ClaimResult:
        if left[0] == 0:
            return real(*args)
        if left[0] is not None:
            left[0] -= 1
        raise OperationError("the worktree could not be cut", 409)

    monkeypatch.setattr(claims, "_begin", boom)


def attempt(claims: Claims) -> None:
    with pytest.raises(OperationError, match="claim of T1 undone"):
        claims.start("T1", "agent", "s1")


def open_decisions(claims: Claims, node_id: str) -> list[str]:
    return [
        d
        for d in claims.nodes.get_dependencies(node_id)
        if stored(claims, d).kind == NodeKind.DECISION
        and stored(claims, d).status == DecisionStatus.OPEN
    ]


def test_a_refused_claim_counts_a_failed_step_and_leaves_the_node_where_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    refuse(claims, monkeypatch)

    attempt(claims)

    node = stored(claims, "T1")
    assert (node.status, node.step_failures, node.investigations) == (Status.READY, 1, 0)
    refused = [e for e in claims.ops.ledger_repo.list_events("T1") if e.command == "claim refused"]
    assert refused[0].payload["step_failures"] == 1


def test_a_refusal_that_repeats_fails_the_node_into_its_investigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    refuse(claims, monkeypatch)

    for _ in range(3):
        attempt(claims)
    monkeypatch.undo()

    node = stored(claims, "T1")
    assert (node.status, node.resume_at, node.investigations) == (
        Status.FAILED,
        Status.READY,
        0,
    )
    assert open_decisions(claims, "T1") == []
    assert claims.start("T1", "agent", "s1").action == Action.INVESTIGATE


def test_a_refused_claim_with_no_investigation_left_asks_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    claims.nodes.save_node(stored(claims, "T1").model_copy(update={"investigations": 99}))
    refuse(claims, monkeypatch)

    for _ in range(3):
        attempt(claims)

    (decision,) = open_decisions(claims, "T1")
    assert (
        stored(claims, decision).title == "T1 failed: investigate, or reopen with your own answer?"
    )


def test_a_claim_that_passes_clears_the_refusals_but_not_a_release_before_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    claims.start("T1", "agent", "s1")
    claims.release("T1", token=tok(claims, "T1"))
    assert stored(claims, "T1").step_failures == 1
    refuse(claims, monkeypatch, times=1)
    attempt(claims)
    assert stored(claims, "T1").step_failures == 2

    assert claims.start("T1", "agent", "s1").action == Action.IMPLEMENT

    assert stored(claims, "T1").step_failures == 1


def test_a_refusal_before_an_undone_claim_still_counts_in_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    refuse(claims, monkeypatch)
    attempt(claims)
    attempt(claims)

    assert claims._refusal_run("T1") == 2


def test_a_claim_that_returns_blocked_counts_nothing(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "T2", files=["b.py"], depends=("T1",))

    assert claims.start("T2", "agent", "s1").action == Action.BLOCKED

    assert stored(claims, "T2").step_failures == 0


def test_a_claim_of_an_unknown_node_or_one_in_a_step_counts_nothing(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    with pytest.raises(OperationError):
        claims.start("nope", "agent", "s1")
    claims.start("T1", "agent", "s1")
    claims._count_refusal("T1", OperationError("late", 409))
    claims._count_refusal("nope", OperationError("late", 404))

    assert stored(claims, "T1").step_failures == 0


def test_a_refusal_of_a_decision_or_a_failed_node_with_no_step_counts_nothing(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    decision = claims.ops.add_decision("Which way?", options=["a|A|x"])
    add(claims, "T3", files=["c.py"], status=Status.FAILED)

    claims._count_refusal(decision, OperationError("late", 409))
    claims._count_refusal("T3", OperationError("late", 409))

    assert stored(claims, "T3").step_failures == 0


def test_a_node_the_lifecycle_cannot_read_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)

    def unreadable(_node: Node) -> None:
        raise LifecycleError("REVIEWED with no outcome")

    monkeypatch.setattr(claims.snapshots, "cycle", unreadable)
    claims._count_refusal("T1", OperationError("late", 409))

    assert stored(claims, "T1").step_failures == 0


def test_an_investigation_is_never_spent_by_a_refusal(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "T5", files=["e.py"], status=Status.FAILED, resume_at=Status.READY)

    claims._count_refusal("T5", OperationError("late", 409))

    node = stored(claims, "T5")
    assert (node.status, node.investigations, node.step_failures) == (Status.FAILED, 0, 0)


def failed_node(claims: Claims, node_id: str = "T1") -> str:
    add(claims, node_id, files=["f.py"], status=Status.FAILED, investigations=1)
    return open_failed_decision(claims.ops, node_id, "its step failed", "")


def settle(claims: Claims, decision: str, effect_less: bool) -> None:
    if effect_less:
        node = stored(claims, decision)
        data = node.frontmatter["decision"]
        for option in data["options"]:
            option["effect"] = DecisionEffect.NONE.value
        claims.nodes.save_node(node)
        claims.ops.answer_decision(decision, option="investigate")
    else:
        claims.ops.answer_decision(decision, option="investigate")


def test_a_failed_decision_answered_with_no_effect_is_asked_again_at_the_next_sweep(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    settle(claims, decision, effect_less=True)
    assert stored(claims, "F1").status == Status.FAILED
    assert open_decisions(claims, "F1") == []

    claims.sweep()

    (again,) = open_decisions(claims, "F1")
    assert again != decision
    claims.sweep()
    assert open_decisions(claims, "F1") == [again]


def test_a_failed_decision_answered_with_an_effect_is_not_asked_again(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    settle(claims, decision, effect_less=False)

    claims.sweep()

    node = stored(claims, "F1")
    assert (node.status, node.resume_at) == (Status.FAILED, Status.READY)
    assert open_decisions(claims, "F1") == []


def test_a_failed_node_whose_last_answer_carries_an_effect_is_not_asked_again(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    settle(claims, decision, effect_less=False)
    node = stored(claims, "F1")
    claims.nodes.save_node(node.model_copy(update={"status": Status.FAILED}))

    claims.sweep()

    assert open_decisions(claims, "F1") == []


def test_a_sweep_skips_a_node_that_is_gone_a_decision_and_a_node_outside_a_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    decision = claims.ops.add_decision("Which way?", options=["a|A|x"])
    monkeypatch.setattr(claims.runtime, "sweep_expired_leases", lambda: ["ghost", decision, "T1"])

    assert claims.sweep() == ["ghost", decision, "T1"]

    assert stored(claims, "T1").status == Status.READY


def test_a_custom_answer_that_reopens_is_not_asked_again(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    claims.ops.answer_decision(decision, text="look again")

    claims.sweep()

    assert stored(claims, "F1").status != Status.FAILED
    assert open_decisions(claims, "F1") == []


def test_a_withdrawn_failed_decision_stays_the_owners_and_discovery_holds_it(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    claims.ops.withdraw_decision(decision, reason="I will decide in person")

    claims.sweep()

    assert stored(claims, "F1").status == Status.FAILED
    assert open_decisions(claims, "F1") == []
    assert f"F1: {OWNERS_FAILED}" in discover_held(claims)


def test_a_failed_node_awaiting_its_decision_is_not_listed_as_held(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    failed_node(claims, "F1")

    assert [h for h in discover_held(claims) if h.startswith("F1:")] == []


def test_a_failed_node_with_an_investigation_left_is_not_asked_again(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "F2", files=["g.py"], status=Status.FAILED, resume_at=Status.READY)

    claims.sweep()

    assert open_decisions(claims, "F2") == []


def test_a_failed_node_with_no_failed_decision_or_one_still_open_is_left_alone(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "F3", files=["h.py"], status=Status.FAILED)
    open_one = failed_node(claims, "F4")

    claims.sweep()

    assert open_decisions(claims, "F3") == []
    assert open_decisions(claims, "F4") == [open_one]


def test_a_failed_node_held_by_a_lease_is_left_alone(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    decision = failed_node(claims, "F1")
    settle(claims, decision, effect_less=True)
    lease = Lease(
        task_id="F1",
        agent_id="a",
        session_id="s",
        branch_name="tm/F1",
        ttl_seconds=3600,
        action=Action.IMPLEMENT,
    )
    assert claims.runtime.claim(lease, [], stored(claims, "F1"), expected=Status.FAILED)

    claims.sweep()

    assert open_decisions(claims, "F1") == []


def discover_held(claims: Claims) -> list[str]:
    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=10)
    held: list[str] = json.loads(payload)["held"]
    return held
