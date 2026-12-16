"""A task of another spec declaring the same file holds nothing, so its claim waits on no landing and
syncs none."""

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


def test_a_task_of_another_spec_declaring_the_same_file_is_never_held_and_syncs_nothing(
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

    claim = claims.start("X", "implementer", "s1")
    assert claim.action == Action.IMPLEMENT and claim.worktree is not None
    assert not (Path(claim.worktree) / "f.py").exists()

    merge = claims.start("Y", "lander", "s1")
    assert merge.action == Action.MERGE and merge.job is not None
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert git(api, "show", "origin/main:f.py") == "Y"
