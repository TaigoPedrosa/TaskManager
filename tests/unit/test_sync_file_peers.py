from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    gated,
    git,
    make_estate,
    push_main,
    unsynced,  # noqa: F401
)

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, Merge, Outcome, Status
from taskmanager.engine.claims import Claims

pytestmark = pytest.mark.usefixtures("unsynced")


def estate(tmp_path: Path) -> Claims:
    """Plan P's branch is cut before anything lands on main, then Y lands there declaring f.py."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    branch_at(claims.root / "api", "tm/P")
    return claims


def land(claims: Claims, node_id: str) -> None:
    push_main(claims.root / "api", "f.py", f"{node_id}\n")
    branch_at(claims.root / "api", f"tm/{node_id}")


def units(claims: Claims, node_id: str) -> list[tuple[str, str, str]]:
    snap = claims.snapshots.build()
    return claims.sync_units(claims._sync_pairs(node_id, snap))


def test_a_task_landed_on_the_target_never_held_a_task_of_a_plan_so_nothing_syncs(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    add(claims, "Y", status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Y")
    attach_landing(claims)

    assert units(claims, "X") == []
    first = claims.start("X", "implementer", "s1")

    assert first.action == Action.IMPLEMENT
    assert first.worktree is not None
    assert not (Path(first.worktree) / "f.py").exists()


def test_a_container_landed_on_the_target_never_held_a_task_of_a_plan_so_nothing_syncs(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    add(claims, "Q", NodeKind.PLAN, status=Status.LANDED)
    add(claims, "Y", parent="Q", merge=Merge.PARENT, status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Q")
    branch_at(claims.root / "api", "tm/Y")

    assert units(claims, "X") == []


def test_a_fix_claim_syncs_nothing_for_a_holder_of_another_branch(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "Y", status=Status.LANDED, files=["f.py"])
    add(
        claims,
        "X",
        parent="P",
        merge=Merge.PARENT,
        files=["f.py"],
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    land(claims, "Y")
    attach_landing(claims)

    assert units(claims, "X") == []
    assert claims.start("X", "fixer", "s1").action == Action.FIX


def test_a_peer_landed_on_the_plan_branch_its_waiter_builds_on_starts_no_sync(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    add(claims, "Y", parent="P", merge=Merge.PARENT, status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Y")

    assert units(claims, "X") == []


def test_a_peer_not_yet_landed_starts_no_sync(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "Y", status=Status.IMPLEMENTED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Y")

    assert units(claims, "X") == []


def test_a_peer_on_another_target_starts_no_sync(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "S2", NodeKind.SPEC, review=True, fix=True, status=Status.LANDED)
    claims.ops.update_node("S2", frontmatter_set={"land_on": "release/y"})
    add(claims, "Y", parent="S2", merge=Merge.PARENT, status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Y")

    assert units(claims, "X") == []


def test_a_carrier_already_in_the_base_starts_no_sync(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    land(claims, "Y")
    branch_at(claims.root / "api", "tm/P")

    assert units(claims, "X") == []


def test_a_peer_squashed_onto_the_target_before_the_plan_was_cut_starts_no_sync(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.LANDED, files=["f.py"])
    add(claims, "X", parent="P", merge=Merge.PARENT, files=["f.py"])
    repo = claims.root / "api"
    branch_at(repo, "tm/Y")
    scratch = tmp_path / "y"
    git(repo, "worktree", "add", "-q", str(scratch), "tm/Y")
    commit(scratch, "f.py", "Y\n", "Y: f.py")
    push_main(repo, "f.py", "Y\n")
    branch_at(repo, "tm/P")
    push_main(repo, "other.py", "unrelated\n")

    assert units(claims, "X") == []
