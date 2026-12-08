from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    git,
    make_estate,
    on_branch,
    push_main,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import job_tok

from taskmanager.core.status import Action, JobState, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")

PASSING = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)
FAILING = Gate(failing_pattern=r"^(FAIL \S+)$", command="exit 1", junit=None, timeout=60)


def estate(tmp_path: Path, gate: Gate) -> tuple[Claims, Landing]:
    repos = {"api": RepoConfig(push=True, gates={"main": gate})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    landing = attach_landing(claims, False)
    landing.sleep = lambda seconds: None
    return claims, landing


def stopped_on_conflict(claims: Claims, landing: Landing) -> str:
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", "tm/T1", "app.py", "branch\n")
    push_main(claims.root / "api", "app.py", "main\n")
    job_id = claims.start("T1", "merger", "s1").job
    assert job_id is not None
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    return job_id


def resolve(claims: Claims) -> Path:
    handed = claims.start("T1", "resolver", "s2")
    assert handed.action == Action.MERGE and handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    return worktree


def test_a_resume_records_what_it_resumed_from_before_the_run_starts(tmp_path: Path) -> None:
    claims, landing = estate(tmp_path, PASSING)
    job_id = stopped_on_conflict(claims, landing)
    stopped = claims.jobs.get(job_id)
    assert stopped is not None
    resolve(claims)

    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.SUCCEEDED

    job = claims.jobs.get(job_id)
    assert job is not None
    assert job.result["resumed_from"] == {
        "reason": "conflict",
        "base_sha": stopped.result["base_sha"],
    }


def test_a_second_stop_for_another_reason_is_not_charged(tmp_path: Path) -> None:
    claims, landing = estate(tmp_path, FAILING)
    job_id = stopped_on_conflict(claims, landing)
    resolve(claims)

    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT

    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "unattributed"
    assert stored(claims, "T1").step_failures == 0


def test_a_second_stop_that_repeats_the_first_is_charged(tmp_path: Path) -> None:
    claims, landing = estate(tmp_path, FAILING)
    job_id = stopped_on_conflict(claims, landing)
    resolve(claims)
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT
    assert claims.start("T1", "agent", "s3").action == Action.MERGE

    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT

    assert stored(claims, "T1").step_failures == 1


def test_a_resume_after_a_red_refuses_a_tracked_change_and_names_it(tmp_path: Path) -> None:
    claims, landing = estate(tmp_path, FAILING)
    job_id = stopped_on_conflict(claims, landing)
    worktree = resolve(claims)
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT
    assert claims.start("T1", "agent", "s3").action == Action.MERGE
    (worktree / "app.py").write_text("edited\n")

    with pytest.raises(OperationError, match="app.py") as refused:
        landing.resume(
            job_id,
            push=True,
            tip_failing=frozenset({"a"}),
            base_failing=frozenset({"a", "b"}),
            token=job_tok(landing, job_id),
        )
    assert refused.value.status_code == 409

    git(worktree, "checkout", "--", "app.py")
    (worktree / "report.xml").write_text("<testsuites/>\n")
    assert (
        landing.resume(
            job_id,
            push=True,
            tip_failing=frozenset({"a"}),
            base_failing=frozenset({"a", "b"}),
            token=job_tok(landing, job_id),
        )
        == JobState.SUCCEEDED
    )
