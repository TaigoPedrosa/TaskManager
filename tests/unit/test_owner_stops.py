"""A landing or sync stop no agent can clear (`no gate`, `no tests`, `no branch`) parks its job,
counts no failed step and asks the owner on the node's landing; `fixed` hands the job to the next
claim, and an `abandon` or `defer` expires the parked job before it sets the node aside."""

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, attach_landing, stored, unsynced  # noqa: F401
from support.owned import job_tok
from test_gate_attribution import PATTERN, claimed, configured, open_estate
from test_gate_counts import REPORTED, SKIPPED, synced

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import (
    Action,
    DecisionEffect,
    DecisionStatus,
    JobState,
    Outcome,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine import git as gitops
from taskmanager.engine import selection
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")

GATED = Gate(command="true", failing_pattern=PATTERN)
OPTIONS = [
    ("fixed", "The cause is fixed", "the next landing agent resumes the job", DecisionEffect.NONE),
    ("abandon", "Abandon the node", "the parked job is expired first", DecisionEffect.ABANDON),
]


def ungated(claims: Claims) -> MergeJobs:
    """A landing engine reading a config with no main gate, so its job stops on `no gate`."""
    return MergeJobs(
        claims.root, configured(None), claims, CacheRepository(claims.nodes.db), claims.jobs, False
    )


def open_asks(claims: Claims) -> list[Node]:
    return claims.nodes.list_nodes(NodeKind.DECISION, DecisionStatus.OPEN)


def offered(claims: Claims) -> tuple[dict[str, Action], list[str]]:
    found, held = selection.candidates(
        claims.snapshots.build(),
        None,
        models=claims.config.models,
        next_step=claims.next_step,
        blocked_reason=claims.blocked_reason,
    )
    return {c.node.id: c.action for c in found}, held


def events(claims: Claims, command: str) -> list[dict[str, Any]]:
    return [
        e.payload for e in claims.ops.ledger_repo.list_events("T1", 500) if e.command == command
    ]


def parked_on_no_gate(estate: Path) -> tuple[Claims, MergeJobs, str]:
    claims = open_estate(estate, GATED)
    _, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    landing = ungated(claims)
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    return claims, landing, job_id


def section_of(claims: Claims, decision_id: str) -> str:
    found = claims.nodes.get_section(decision_id, "context")
    assert found is not None
    return found.content


def registered(claims: Claims) -> list[Path]:
    return [e.path for e in gitops.worktree_entries(claims.root / "api")]


def test_a_landing_with_no_gate_stays_parked_counts_nothing_and_asks_the_owner_on_its_landing(
    estate: Path,
) -> None:
    claims, _, job_id = parked_on_no_gate(estate)

    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.NEEDS_AGENT
    node = stored(claims, "T1")
    assert (node.status, node.step_failures) == (Status.MERGING, 0)
    lease = claims.runtime.get_lease("T1")
    assert lease is not None and lease.ttl_seconds is None
    [ask] = open_asks(claims)
    detail = str(job.result["detail"])
    assert ask.title == f"Job {job_id} landing T1 on {job.target} stopped on no gate: {detail}"
    data = read_decision(ask)
    assert [(o.key, o.label, o.description, o.effect) for o in data.options] == OPTIONS
    assert claims.nodes.landing_dependencies("T1") == [ask.id]
    context = section_of(claims, ask.id)
    assert f"jobs/{job_id}.log" in context and "tip run" not in context


def test_discovery_holds_the_parked_landing_until_fixed_then_hands_it_over_and_a_repeat_counts_nothing(
    estate: Path,
) -> None:
    claims, landing, job_id = parked_on_no_gate(estate)
    [ask] = open_asks(claims)

    chosen, held = offered(claims)
    refused = claims.start("T1", "agent", "s1")

    assert "T1" not in chosen and f"T1: awaiting decision {ask.id}" in held
    assert (refused.action, refused.reason) == (Action.BLOCKED, f"awaiting decision {ask.id}")

    claims.ops.answer_decision(ask.id, "fixed")
    chosen, _ = offered(claims)
    handed = claims.start("T1", "agent", "s1")

    assert chosen["T1"] == Action.MERGE
    assert (handed.action, handed.job) == (Action.MERGE, job_id)
    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.NEEDS_AGENT
    assert stored(claims, "T1").step_failures == 0
    assert events(claims, "job stopped again") == []
    [again] = open_asks(claims)
    assert again.id != ask.id and claims.nodes.landing_dependencies("T1") == [ask.id, again.id]


def test_a_landing_whose_tip_and_base_ran_no_test_asks_the_owner_with_the_end_of_each_run(
    estate: Path,
) -> None:
    claims = open_estate(estate, REPORTED, {"junit.xml": SKIPPED, "exit.txt": "0\n"})
    landing, job_id = claimed(claims, "T1", {"junit.xml": "<testsuite/>", "exit.txt": "0\n"})

    assert landing.run(job_id) == JobState.NEEDS_AGENT

    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "no tests"
    [ask] = open_asks(claims)
    assert ask.title.startswith(f"Job {job_id} landing T1 on {job.target} stopped on no tests: ")
    context = section_of(claims, ask.id)
    assert f"tip run:\n{job.result['tip']}" in context
    assert f"base run:\n{job.result['base']}" in context
    assert stored(claims, "T1").step_failures == 0


def test_a_landing_whose_branch_is_missing_asks_the_owner_and_abandon_expires_its_job(
    estate: Path,
) -> None:
    claims = open_estate(estate, GATED)
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    landing = attach_landing(claims)
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None
    assert landing.run(started.job) == JobState.NEEDS_AGENT
    [ask] = open_asks(claims)
    assert "stopped on no branch: tm/T1 does not exist in api" in ask.title

    claims.ops.answer_decision(ask.id, "abandon")

    job = claims.jobs.get(started.job)
    assert job is not None and job.state == JobState.EXPIRED and job.worktree is None
    node = stored(claims, "T1")
    assert (node.status, node.step_failures) == (Status.ABANDONED, 0)
    assert claims.runtime.get_lease("T1") is None


@pytest.mark.parametrize("effect", [DecisionEffect.ABANDON, DecisionEffect.DEFER])
def test_setting_a_parked_node_aside_expires_its_job_and_drops_its_worktree_first(
    estate: Path, effect: DecisionEffect
) -> None:
    claims, _, job_id = parked_on_no_gate(estate)
    job = claims.jobs.get(job_id)
    assert job is not None and job.worktree is not None
    worktree = Path(job.worktree).resolve()
    assert worktree in registered(claims)
    ruling = claims.ops.add_decision(
        "Set T1 aside?", options=[f"go|Go|sets it aside|{effect}"], blocks_merge=["T1"]
    )

    claims.ops.answer_decision(ruling, "go")

    expired = claims.jobs.get(job_id)
    assert expired is not None and expired.state == JobState.EXPIRED
    assert not worktree.exists() and worktree not in registered(claims)
    node = stored(claims, "T1")
    reached = Status.ABANDONED if effect == DecisionEffect.ABANDON else Status.DEFERRED
    assert (node.status, node.step_failures, node.claimed_from) == (reached, 0, None)
    assert claims.runtime.get_lease("T1") is None


def test_a_parked_worktree_git_refuses_to_drop_is_logged_and_the_node_is_still_set_aside(
    estate: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    claims, _, job_id = parked_on_no_gate(estate)
    [ask] = open_asks(claims)

    def refuse(*_args: object, **_kwargs: object) -> str:
        raise subprocess.CalledProcessError(128, ["git", "worktree", "prune"], stderr="locked")

    monkeypatch.setattr(gitops, "drop_worktree", refuse)
    with caplog.at_level(logging.WARNING):
        claims.ops.answer_decision(ask.id, "abandon")

    assert f"kept the worktree of job {job_id}" in caplog.text
    assert stored(claims, "T1").status == Status.ABANDONED


def test_a_parked_job_an_agent_holds_is_a_running_step_and_refuses_the_abandon(
    estate: Path,
) -> None:
    claims, _, job_id = parked_on_no_gate(estate)
    [ask] = open_asks(claims)
    claims.ops.answer_decision(ask.id, "fixed")
    assert claims.start("T1", "agent", "s1").job == job_id
    ruling = claims.ops.add_decision(
        "Abandon T1?", options=["go|Go|abandons it|abandon"], blocks_merge=["T1"]
    )

    with pytest.raises(OperationError, match="while a step runs"):
        claims.ops.answer_decision(ruling, "go")

    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.NEEDS_AGENT
    assert stored(claims, "T1").status == Status.MERGING


def test_a_sync_whose_parent_gate_ran_no_test_is_held_from_agents_until_the_owner_answers(
    tmp_path: Path,
) -> None:
    parent = Gate(command="exit 1", junit="out/*.xml", timeout=60)
    claims, landing, job_id = synced(tmp_path, parent)

    assert landing.run(job_id) == JobState.NEEDS_AGENT

    job = claims.jobs.get(job_id)
    assert job is not None
    [ask] = open_asks(claims)
    source = job.result["source"]
    assert ask.title.startswith(
        f"Job {job_id} syncing {source} into {job.target} for X stopped on no tests: "
    )
    assert claims.nodes.landing_dependencies("X") == [ask.id]
    chosen, held = offered(claims)
    assert "X" not in chosen and f"X: awaiting decision {ask.id}" in held
    refused = claims.start("X", "agent", "s1")
    assert (refused.action, refused.reason) == (Action.BLOCKED, f"awaiting decision {ask.id}")

    claims.ops.answer_decision(ask.id, "fixed")

    handed = claims.start("X", "agent", "s1")
    assert (handed.action, handed.job) == (Action.SYNC, job_id)


def test_a_parked_sync_waits_on_no_decision_that_holds_only_its_nodes_work(
    tmp_path: Path,
) -> None:
    claims, landing, job_id = synced(tmp_path, Gate(command="exit 1", junit=None, timeout=60))
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    claims.ops.add_decision("Rework X?", blocks=["X"])

    handed = claims.start("X", "agent", "s1")

    assert (handed.action, handed.job) == (Action.SYNC, job_id)
