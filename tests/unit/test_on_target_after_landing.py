"""A reviewed plan is reviewed before its one merge, which makes it DONE. From that merge until a
write moves it back before merging, its code is on its target: its dependents stay claimable and
its migration writers leave the chain."""

from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    gated,
    make_estate,
    on_branch,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import tok

from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import Action, FindingState, Merge, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.stepgraph import migration_writers
from taskmanager.renderers.importers import BulkImporter

MIGRATION = ["api/migrations/versions/001_add.py"]

pytestmark = pytest.mark.usefixtures("unsynced")


def plan_estate(tmp_path: Path) -> Claims:
    """Spec S over plan P (review on), reviewed and mid-merge, whose children land on P's branch:
    C, and W, which writes a migration. Task X, under S, depends on C."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        parent="S",
        review=True,
        status=Status.MERGING,
        claimed_from=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "C", parent="P", merge=Merge.PARENT, status=Status.DONE, checks=False)
    add(
        claims,
        "W",
        parent="P",
        merge=Merge.PARENT,
        status=Status.DONE,
        files=MIGRATION,
        checks=False,
    )
    add(claims, "X", parent="S", depends=("C",))
    return claims


def landed_plan(tmp_path: Path) -> Claims:
    claims = plan_estate(tmp_path)
    assert claims.landed("P", "api: landed on main", "c0ffee") == Status.DONE
    return claims


def blocked(claims: Claims, node_id: str = "X") -> str | None:
    snap = claims.snapshots.build()
    return claims.blocked_reason(stored(claims, node_id), snap, Action.IMPLEMENT)


def chain(claims: Claims) -> list[str]:
    return [n.id for n in migration_writers(claims.snapshots.build(), "api")]


def state(claims: Claims) -> tuple[Status, str | None, list[str]]:
    return Status(stored(claims, "P").status), blocked(claims), chain(claims)


def test_the_merged_plan_is_done_and_on_its_target(tmp_path: Path) -> None:
    assert state(landed_plan(tmp_path)) == (Status.DONE, None, [])


def test_a_plan_whose_landing_failed_is_off_its_target_through_its_fix_and_review(
    tmp_path: Path,
) -> None:
    claims = plan_estate(tmp_path)
    claims.landing_failed("P", "api: verifications red on main")
    seen = [state(claims)]
    claims.start("P", "fixer", "s1")
    seen.append(state(claims))
    claims.answer_finding(
        "P", 1, FindingState.DISPUTED, "the gate was flaky", token=tok(claims, "P")
    )
    claims.complete("P", token=tok(claims, "P"))
    seen.append(state(claims))
    claims.start("P", "reviewer", "s1")
    seen.append(state(claims))

    waits = ("waits on C", ["W"])
    assert seen == [
        (Status.REVIEWED, *waits),
        (Status.FIXING, *waits),
        (Status.FIXED, *waits),
        (Status.REVIEWING, *waits),
    ]


@pytest.mark.parametrize(
    ("to", "outcome"),
    [(Status.READY, None), (Status.FIXED, Outcome.REJECT)],
)
def test_a_reset_to_before_landed_moves_the_plan_back_before_landing(
    tmp_path: Path, to: Status, outcome: Outcome | None
) -> None:
    claims = landed_plan(tmp_path)

    claims.reset("P", to, "redo it", outcome)

    assert state(claims) == (to, "waits on C", ["W"])


def test_a_reviewed_plan_with_nothing_to_merge_takes_its_review_before_it_is_on_its_target(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", review=True)
    add(
        claims,
        "C",
        parent="P",
        merge=Merge.PARENT,
        status=Status.MERGING,
        claimed_from=Status.REVIEWED,
        outcome=Outcome.APPROVE,
    )
    add(claims, "X", depends=("C",))

    claims.landed("C", "api: landed on tm/P", "c0ffee")
    assert stored(claims, "P").status == Status.IMPLEMENTED
    claims.start("P", "reviewer", "s1")

    assert (stored(claims, "P").status, blocked(claims)) == (Status.REVIEWING, "waits on C")


def test_a_write_from_a_copy_read_before_the_landing_leaves_the_plan_on_its_target(
    tmp_path: Path,
) -> None:
    claims = plan_estate(tmp_path)
    before = stored(claims, "P")
    claims.landed("P", "api: landed on main", "c0ffee")

    claims.nodes.save_node(before.model_copy(update={"title": "renamed"}), keep_cycle=True)

    assert state(claims) == (Status.DONE, None, [])


def test_reimporting_the_landed_plan_keeps_it_on_its_target_unless_it_states_a_status(
    tmp_path: Path,
) -> None:
    claims = landed_plan(tmp_path)
    importer = BulkImporter(claims.nodes)

    importer.import_dict({"spec": {"id": "S", "title": "S"}, "plans": [{"id": "P", "title": "P"}]})
    kept = state(claims)
    importer.import_dict(
        {"plans": [{"id": "P", "title": "P", "status": "REVIEWED", "outcome": "reject"}]}
    )

    assert (kept, state(claims)) == (
        (Status.DONE, None, []),
        (Status.REVIEWED, "waits on C", ["W"]),
    )


def test_a_plan_imported_with_its_children_keeps_the_on_target_it_states(tmp_path: Path) -> None:
    claims = plan_estate(tmp_path)

    BulkImporter(claims.nodes).import_dict(
        {
            "spec": {"id": "S", "title": "S"},
            "plans": [
                {
                    "id": "P2",
                    "title": "P2",
                    "status": "REVIEWED",
                    "outcome": "reject",
                    "on_target": True,
                    "tasks": [
                        {"id": "N", "title": "N", "status": "DONE", "merge": "parent"},
                    ],
                }
            ],
        }
    )

    assert stored(claims, "P2").on_target


def test_verify_reads_a_squashed_container_at_its_landing(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", review=True, status=Status.DONE)
    # Verifications read a node's own repository, which a container only has when it names one.
    claims.nodes.save_node(stored(claims, "P").model_copy(update={"target_repo": "api"}))
    on_branch(claims.root / "api", "tm/P", "a.py", "a\n")
    claims.nodes.add_verification(
        NodeVerification(
            node_id="P",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="ref",
            expected_pattern='test "$TM_VERIFY_REF" = origin/main',
        )
    )

    passed, results = claims.ops.run_verifications("P")

    assert passed, [r.message for r in results]
