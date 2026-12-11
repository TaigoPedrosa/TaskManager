"""A waiter held on a file another spec's task declares is freed by that task landing alone on
the target, and its claim syncs the landing into each branch it builds on."""

import sys
from pathlib import Path

import pytest

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Status

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    declare,
    gated,
    git,
    make_estate,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok

pytestmark = pytest.mark.usefixtures("unsynced")


def test_a_waiter_freed_by_another_specs_landing_syncs_it_into_its_plan_and_spec_branches(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "SA", NodeKind.SPEC)
    add(claims, "SB", NodeKind.SPEC)
    add(claims, "PB", NodeKind.PLAN, parent="SB", merge=Merge.PARENT)
    add(claims, "Y", parent="SA", merge=Merge.SPEC, review=False, fix=False, files=["f.py"])
    add(claims, "X", parent="PB", merge=Merge.PARENT, review=False, fix=False, files=["f.py"])
    api = claims.root / "api"
    branch_at(api, "tm/SB")
    branch_at(api, "tm/PB")
    landing = attach_landing(claims)

    started = claims.start("Y", "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None
    commit(Path(started.worktree), "f.py", "Y\n", "Y: f.py")
    declare(claims, "Y", "f.py")
    proved(claims, "Y")
    assert claims.complete("Y", token=tok(claims, "Y")) == Status.IMPLEMENTED

    held = claims.start("X", "implementer", "s1")
    assert held.action == Action.BLOCKED
    assert held.reason is not None and "wait on Y to land" in held.reason

    merge = claims.start("Y", "lander", "s1")
    assert merge.action == Action.MERGE and merge.job is not None
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert git(api, "show", "origin/main:f.py") == "Y"

    syncing: list[str] = []
    claim = claims.start("X", "implementer", "s1")
    while claim.action == Action.BLOCKED:
        assert claim.job is not None, claim
        syncing.append(claim.reason or "")
        assert landing.run(claim.job) == JobState.SUCCEEDED
        claim = claims.start("X", "implementer", "s1")

    assert syncing == ["syncing tm/SB", "syncing tm/PB"]
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/SB")
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/PB")
    assert claim.action == Action.IMPLEMENT and claim.worktree is not None
    assert (Path(claim.worktree) / "f.py").read_text() == "Y\n"
