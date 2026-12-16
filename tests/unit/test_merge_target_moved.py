from pathlib import Path

import pytest
from lifecycle_estate import attach_landing, push_main, stored, unsynced  # noqa: F401
from test_own_target_sync import container, shown, units_of

from taskmanager.core.status import Action, DisplayStatus, JobKind, JobState, Status

pytestmark = pytest.mark.usefixtures("unsynced")


def test_a_merge_ref_conflict_ends_the_job_as_target_moved_and_the_next_claim_syncs(
    tmp_path: Path,
) -> None:
    claims = container(tmp_path, "app.py")
    api = claims.root / "api"
    landing = attach_landing(claims)
    claimed = claims.start("P", "merger", "s1")
    assert claimed.action == Action.MERGE
    assert claimed.job is not None
    before = stored(claims, "P")
    push_main(api, "app.py", "main\n")

    assert landing.run(claimed.job) == JobState.CONDITION_UNMET

    job = claims.jobs.get(claimed.job)
    assert job is not None and job.kind == JobKind.MERGE
    assert job.result["reason"] == "target moved"
    node = stored(claims, "P")
    assert (node.status, node.merge_attempts, node.step_failures, node.review_cycles) == (
        Status.REVIEWED,
        before.merge_attempts,
        before.step_failures,
        before.review_cycles,
    )
    assert shown(claims, "P") != DisplayStatus.BLOCKED_BY_SYNC
    assert claims.runtime.get_lease("P") is None

    again = claims.start("P", "merger", "s1")

    assert (again.action, again.reason) == (Action.BLOCKED, "syncing tm/P")
    assert again.job is not None and again.job != claimed.job
    assert units_of(claims, again.job) == [["origin/main", "tm/P", "api", False]]
    synced = claims.jobs.get(again.job)
    assert synced is not None and synced.kind == JobKind.SYNC
