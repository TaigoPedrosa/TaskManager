"""A task branch with no commit of its own is the node's defect, not a landing already done."""

from pathlib import Path

import pytest
from lifecycle_estate import add, branch_at, git, section, stored, unsynced  # noqa: F401
from test_landing import TRUE, estate_with, land, merges_of, reviewed_task, verification

from taskmanager.core.status import JobState, Outcome, Status
from taskmanager.db.schema import MIGRATED_PROOF

pytestmark = pytest.mark.usefixtures("unsynced")


def test_a_task_branch_with_no_commit_of_its_own_is_its_own_defect_and_lands_nothing(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    branch_at(api, "tm/T1")
    verification(claims, "T1", "api/missing.py")
    before = git(api, "ls-remote", "origin", "refs/heads/main")

    job_id, state = land(claims, landing)

    assert state == JobState.OWN_DEFECT
    job = claims.jobs.get(job_id)
    assert job is not None
    assert job.result["finding"] == "tm/T1 carries no commit of its own: nothing was landed"
    assert "already_landed" not in job.result
    assert git(api, "ls-remote", "origin", "refs/heads/main") == before
    assert stored(claims, "T1").status == Status.REVIEWED
    assert "verifications red" not in section(claims, "T1", "merge")


def test_a_task_landing_killed_after_its_push_still_resumes_as_landed(tmp_path: Path) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    reviewed_task(claims)
    verification(claims, "T1", "api/feature.py")
    killed = tmp_path / "killed"
    git(api, "worktree", "add", "-q", "--detach", str(killed), "origin/main")
    git(killed, "merge", "-q", "--no-ff", "-m", "merge(T1): merge tm/T1 into main", "tm/T1")
    git(killed, "push", "-q", "origin", "HEAD:main")

    job_id, state = land(claims, landing)

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["already_landed"] is True
    assert stored(claims, "T1").status == Status.DONE
    git(api, "fetch", "-q", "origin")
    assert merges_of(api, "T1") == 1


def test_a_fix_cut_after_its_own_landing_with_every_finding_disputed_lands_nothing_and_verifies(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    reviewed_task(claims)
    verification(claims, "T1", "api/feature.py")
    assert land(claims, landing)[1] == JobState.SUCCEEDED
    git(api, "fetch", "-q", "origin")
    git(api, "branch", "-f", "tm/T1", "origin/main")
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)

    job_id, state = land(claims, landing)

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["already_landed"] is True
    assert merges_of(api, "T1") == 1


def test_a_landing_that_reaches_verify_with_no_earlier_run_verifies_the_target_as_run_by_its_job(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    reviewed_task(claims)
    verification(claims, "T1", "api/README.md")
    git(claims.root / "api", "push", "-q", "origin", "tm/T1:main")
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None
    job = claims.jobs.get(started.job)
    assert job is not None
    job.step = "merge"
    job.result["already_landed"] = True
    claims.jobs.update(job)

    state = landing.run(started.job)

    assert state == JobState.SUCCEEDED
    ran = [r for r in claims.nodes.get_verification_results("T1") if r.ran_by != MIGRATED_PROOF]
    assert {r.ran_by for r in ran} == {started.job}


def test_a_red_verify_on_the_target_keeps_its_report_in_the_verify_run_and_names_the_log(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    reviewed_task(claims)
    verification(claims, "T1", "api/missing.py")
    git(claims.root / "api", "push", "-q", "origin", "tm/T1:main")
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None
    job = claims.jobs.get(started.job)
    assert job is not None
    job.step = "merge"
    job.result["already_landed"] = True
    claims.jobs.update(job)

    assert landing.run(started.job) == JobState.OWN_DEFECT

    stored_job = claims.jobs.get(started.job)
    assert stored_job is not None
    log = claims.root / ".taskmanager" / "jobs" / f"{started.job}.log"
    assert f"full output: {log}, run verify" in str(stored_job.result["finding"])
    run = landing.read_log(started.job, "verify")
    assert run.splitlines()[0].endswith(" red ===")
    assert "FAIL file_exists api/missing.py" in run
