"""A landing waiting on a branch lock parks on tm's own condition and counts nothing; a push lost
to a moving branch retries one more round, and any other refusal asks the owner with its errors."""

import runpy
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from lifecycle_estate import add, stored, unsynced  # noqa: F401
from support.clock import FakeClock
from support.closing import closed_with_test
from support.owned import job_tok
from test_gate_attribution import PATTERN
from test_landing import TRUE, estate_with, land, plan_on_spec_branch
from test_landing_push import REFUSED, UNREACHABLE, pushing, ran, remote
from test_landing_push import estate as push_estate
from test_owner_stops import open_asks, parked_on_no_gate, section_of

from taskmanager.core.models import Job
from taskmanager.core.status import ConditionStage, JobKind, JobState, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import conditions
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.merge.push import PUSH_TRIES

pytestmark = pytest.mark.usefixtures("unsynced")

MOVED = (
    " ! [rejected]        HEAD -> main (fetch first)\n"
    "error: failed to push some refs to 'example.test:org/api.git'"
)
GATE = Gate(command="true", failing_pattern=PATTERN)


def refusing(monkeypatch: pytest.MonkeyPatch, *stderrs: str) -> list[str]:
    """Every push is refused with the next stderr, the last one repeating; the target never
    moves, so no try ends in a merge."""
    pushes: list[str] = []
    monkeypatch.setattr(gitops, "ls_remote", lambda _r, _remote, ref: ("base", ran("ls-remote")))

    def push(
        _worktree: Path, _remote: str | None, target: str, _lease: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        stderr = stderrs[min(len(pushes), len(stderrs) - 1)]
        pushes.append(target)
        return ran("push", "-q", "origin", f"HEAD:refs/heads/{target}", code=1, stderr=stderr)

    monkeypatch.setattr(gitops, "push", push)
    return pushes


def other_job(claims: Claims, state: JobState = JobState.RUNNING) -> Job:
    add(claims, "Z")
    return claims.jobs.create(
        Job(kind=JobKind.MERGE, node_id="Z", repo="api", target="tm/S", state=state, step="merge")
    )


def test_tries_lost_to_a_moved_branch_run_one_more_round_then_ask_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = push_estate(tmp_path)
    pushes = refusing(monkeypatch, MOVED)
    job = pushing(claims)

    assert landing._push(job) == "merge"
    assert (job.result["push_tries"], job.result["push_retried"]) == (0, True)
    assert not open_asks(claims)

    assert landing._push(job) == JobState.NEEDS_AGENT

    assert len(pushes) == 2 * PUSH_TRIES
    assert job.result["reason"] == "push_failed"
    assert stored(claims, "T1").step_failures == 0
    [ask] = open_asks(claims)
    assert ask.title == (
        f"Job {job.id} landing T1 on main stopped on push_failed: "
        f"{PUSH_TRIES} tries to move main failed"
    )
    assert section_of(claims, ask.id).count("(fetch first)") == 2 * PUSH_TRIES


def test_a_try_git_failed_for_another_reason_asks_the_owner_with_every_error_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = push_estate(tmp_path)
    pushes = refusing(monkeypatch, MOVED, REFUSED)
    job = pushing(claims)

    assert landing._push(job) == JobState.NEEDS_AGENT

    assert len(pushes) == PUSH_TRIES
    assert "push_retried" not in job.result
    [ask] = open_asks(claims)
    context = section_of(claims, ask.id)
    assert "(fetch first)" in context and "protected branch hook declined" in context
    assert claims.nodes.landing_dependencies("T1") == [ask.id]
    lease = claims.runtime.get_lease("T1")
    assert lease is None or lease.ttl_seconds is None


def test_an_unreachable_remote_asks_the_owner_without_a_second_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = push_estate(tmp_path)
    remote(monkeypatch, ["", "", ""])
    job = pushing(claims)

    assert landing._push(job) == JobState.NEEDS_AGENT

    [ask] = open_asks(claims)
    assert UNREACHABLE in section_of(claims, ask.id)


def test_a_resume_gives_the_job_its_second_round_again(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, job_id = parked_on_no_gate(estate)
    job = claims.jobs.get(job_id)
    assert job is not None
    job.result["push_retried"] = True
    claims.jobs.update(job)
    [ask] = open_asks(claims)
    claims.ops.answer_decision(ask.id, "fixed")
    claims.start("T1", "agent", "s1")
    monkeypatch.setattr(landing, "run", lambda _id: JobState.NEEDS_AGENT)

    landing.resume(job_id, token=job_tok(landing, job_id))

    resumed = claims.jobs.get(job_id)
    assert resumed is not None and "push_retried" not in resumed.result


def test_a_container_landing_that_lost_its_tries_to_a_moving_branch_runs_a_second_round(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    plan_on_spec_branch(claims)
    claims.start("P", "merger", "s1")
    [job] = claims.jobs.for_node("P")
    job.result.update(push_tries=PUSH_TRIES, push_retried=False)

    assert landing._move_branch(job, tmp_path, "pushed", "merge", "checks") == "merge"

    assert (job.result["push_tries"], job.result["push_retried"]) == (0, True)


def test_a_landing_waiting_on_a_branch_lock_parks_on_tms_condition_and_lands_once_it_is_free(
    tmp_path: Path, clock: FakeClock
) -> None:
    claims, landing = estate_with(tmp_path, TRUE, condition_ttl=1)
    api = plan_on_spec_branch(claims)
    clock.into("taskmanager.engine.merge.jobs", "taskmanager.db.cache_repo")
    holder = other_job(claims)
    assert claims.jobs.acquire_branch("api", "tm/S", holder.id)
    before = gitops.rev_parse(api, "tm/S")

    job_id, state = land(claims, landing, "P")

    assert state == JobState.CONDITION_UNMET
    node = stored(claims, "P")
    assert (node.status, node.step_failures, node.merge_attempts) == (Status.REVIEWED, 0, 0)
    assert gitops.rev_parse(api, "tm/S") == before
    [wait] = claims.nodes.get_conditions("P")
    assert wait.stage == ConditionStage.MERGE
    assert wait.needs == f"{conditions.BRANCH_LOCK}: api tm/S is held by another job"
    assert not Path(claims.jobs.get(job_id).worktree or "x").exists()  # type: ignore[union-attr]
    assert subprocess.run(wait.command, shell=True, cwd=claims.root, check=False).returncode == 1
    held = claims.start("P", "merger", "s1")
    assert "branch-lock" in (held.reason or "")

    holder.state = JobState.SUCCEEDED
    assert claims.jobs.set_state(holder, {JobState.RUNNING})
    clock.advance(2)
    assert subprocess.run(wait.command, shell=True, cwd=claims.root, check=False).returncode == 0

    assert land(claims, landing, "P")[1] == JobState.SUCCEEDED
    assert claims.nodes.get_conditions("P") == []
    assert gitops.rev_parse(api, "tm/S") != before


def test_the_lock_test_is_free_with_no_lock_or_a_holder_that_has_ended(tmp_path: Path) -> None:
    claims, _ = estate_with(tmp_path, TRUE)
    db = closed_with_test(DatabaseManager(claims.root / ".taskmanager"))
    assert conditions.branch_lock_free(db, "api", "tm/S")
    holder = other_job(claims)
    claims.jobs.acquire_branch("api", "tm/S", holder.id)
    assert not conditions.branch_lock_free(db, "api", "tm/S")
    assert conditions.branch_lock_free(db, "api", "tm/other")
    holder.state = JobState.EXPIRED
    claims.jobs.set_state(holder, {JobState.RUNNING})
    assert conditions.branch_lock_free(db, "api", "tm/S")


@pytest.mark.parametrize("held", [True, False])
def test_the_condition_module_exits_by_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    claims, _ = estate_with(tmp_path, TRUE)
    if held:
        claims.jobs.acquire_branch("api", "tm/S", other_job(claims).id)
    command = conditions.branch_lock_command(claims.root, "api", "tm/S")
    monkeypatch.setattr(sys, "argv", ["conditions", *shlex.split(command)[3:]])

    with pytest.raises(SystemExit) as exit_:
        runpy.run_module("taskmanager.engine.conditions", run_name="__main__")

    assert exit_.value.code == (1 if held else 0)
