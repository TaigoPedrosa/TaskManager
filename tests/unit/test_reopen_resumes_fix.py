"""An owner's reopen of a failed node keeps the fix its rejection or failed landing still owes."""

from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate, stored, unsynced  # noqa: F401

from taskmanager.core import lifecycle
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Action, Cycle
from taskmanager.core.status import Outcome, Status
from taskmanager.engine.claims import Claims

pytestmark = pytest.mark.usefixtures("unsynced")


def reopened(
    claims: Claims,
    node_id: str,
    *,
    kind: NodeKind,
    status: Status,
    outcome: Outcome | None,
    fix: bool = True,
) -> tuple[Status, Outcome | None, Action | None]:
    add(
        claims,
        node_id,
        kind,
        status=status,
        outcome=outcome,
        fix=fix,
        review=fix,
        review_cycles=3,
        merge_attempts=2,
        step_failures=1,
    )
    if kind == NodeKind.PLAN:
        add(claims, f"{node_id}-child", parent=node_id, status=Status.DONE)
    claims.reopen(node_id, "again")
    node = stored(claims, node_id)
    assert (node.review_cycles, node.merge_attempts, node.step_failures) == (0, 0, 0)
    return node.status, node.outcome, lifecycle.next_action(claims.snapshots.cycle(node))


def test_a_failed_node_with_fix_on_resumes_at_its_fix(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)

    for kind in (NodeKind.TASK, NodeKind.PLAN):
        for outcome in (Outcome.REJECT, Outcome.MERGE_FAILED):
            got = reopened(
                claims, f"{kind}-{outcome}", kind=kind, status=Status.FAILED, outcome=outcome
            )
            # A reopen counts no review, and a container merges only after one.
            unreviewed = kind == NodeKind.PLAN and outcome == Outcome.MERGE_FAILED
            assert got == (Status.REVIEWED, outcome, Action.REVIEW if unreviewed else Action.FIX)


def test_every_other_reopen_starts_over(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    cases = [
        (Status.FAILED, Outcome.REJECT, False),
        (Status.FAILED, Outcome.MERGE_FAILED, False),
        (Status.FAILED, None, True),
        (Status.FAILED, Outcome.APPROVE, True),
        (Status.DEFERRED, Outcome.REJECT, True),
        (Status.ABANDONED, Outcome.MERGE_FAILED, True),
    ]

    for number, (status, outcome, fix) in enumerate(cases):
        got, kept, _ = reopened(
            claims, f"N{number}", kind=NodeKind.TASK, status=status, outcome=outcome, fix=fix
        )
        assert (got, kept) == (Status.READY, None)


def test_a_completed_node_does_not_reopen() -> None:
    with pytest.raises(lifecycle.LifecycleError):
        lifecycle.reopen(Cycle(Status.DONE, outcome=Outcome.REJECT), False)


def test_a_failed_node_already_on_its_target_reopens_to_land_again() -> None:
    c = Cycle(
        status=Status.FAILED, container=True, fix=True, outcome=Outcome.REJECT, on_target=True
    )

    assert lifecycle.reopen(c, children_all_completed=True).status == Status.IMPLEMENTED


@pytest.mark.parametrize("outcome", [Outcome.REJECT, Outcome.MERGE_FAILED])
def test_a_new_branch_reopen_starts_over_instead_of_resuming_the_fix(outcome: Outcome) -> None:
    c = Cycle(Status.FAILED, review=True, fix=True, outcome=outcome)

    assert lifecycle.reopen(c, False).status == Status.REVIEWED
    got = lifecycle.reopen(c, False, new_branch=True)

    assert (got.status, got.outcome) == (Status.READY, None)


def test_claims_reopen_with_a_new_branch_starts_a_failed_fix_over(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "N", NodeKind.TASK, status=Status.FAILED, outcome=Outcome.REJECT, fix=True)

    claims.reopen("N", "again", new_branch=True)

    node = stored(claims, "N")
    assert (node.status, node.outcome) == (Status.READY, None)
