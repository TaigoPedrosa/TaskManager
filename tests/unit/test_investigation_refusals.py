"""The refusals a reopen of a node meets from its ancestors, judged on one snapshot."""

from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    make_estate,
    unsynced,  # noqa: F401
)

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import IN_STEP, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.validation import investigation_refusals

pytestmark = pytest.mark.usefixtures("unsynced")


def messages(claims: Claims, node_id: str) -> list[str]:
    return [r.message for r in investigation_refusals(claims.snapshots.build(), node_id)]


def stepped(status: Status) -> dict[str, object]:
    return {"claimed_from": Status.IMPLEMENTED} if status in IN_STEP else {}


def task_under_plan(tmp_path: Path, plan_status: Status) -> Claims:
    claims = make_estate(tmp_path)
    add(claims, "P", NodeKind.PLAN, status=plan_status, **stepped(plan_status))
    add(claims, "T", parent="P", status=Status.FAILED)
    return claims


@pytest.mark.parametrize("status", [Status.DEFERRED, Status.ABANDONED, Status.FAILED])
def test_a_set_aside_or_failed_plan_must_be_reopened_first(tmp_path: Path, status: Status) -> None:
    claims = task_under_plan(tmp_path, status)

    assert messages(claims, "T") == [f"T: P is {status}; reopen P first"]


def test_a_plan_whose_code_is_on_its_target_is_reopened_or_replaced(tmp_path: Path) -> None:
    claims = task_under_plan(tmp_path, Status.DONE)

    assert messages(claims, "T") == ["T: P is DONE; reopen P first, or file a new plan instead"]


def test_a_plan_in_a_step_makes_the_reopen_wait(tmp_path: Path) -> None:
    claims = task_under_plan(tmp_path, Status.MERGING)

    assert messages(claims, "T") == ["T: P is in a step; wait for it to end, or stop it"]


def test_a_plan_holding_a_live_lease_makes_the_reopen_wait(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "P", NodeKind.PLAN, status=Status.IMPLEMENTED, review=True)
    add(claims, "T", parent="P", status=Status.FAILED)
    claims.start("P", "reviewer", "s1")

    assert messages(claims, "T") == ["T: P is in a step; wait for it to end, or stop it"]


def test_a_deferred_spec_refuses_through_a_ready_plan(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC, status=Status.DEFERRED)
    add(claims, "P", NodeKind.PLAN, parent="S")
    add(claims, "T", parent="P", status=Status.FAILED)

    assert messages(claims, "T") == ["T: S is DEFERRED; reopen S first"]


def test_ancestors_that_are_all_ready_refuse_nothing(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S")
    add(claims, "T", parent="P", status=Status.FAILED)

    assert messages(claims, "T") == []
