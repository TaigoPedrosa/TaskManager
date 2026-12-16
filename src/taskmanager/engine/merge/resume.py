"""Resuming a stopped merge or sync job at the step its reason names."""

from pathlib import Path
from typing import Literal

from taskmanager.core.models import GateRun, Job, LedgerEvent
from taskmanager.core.status import JobKind, JobState
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.merge.jobs import CHECKS, MERGE, MERGE_REF
from taskmanager.engine.merge.stops import Stops
from taskmanager.engine.operations import OperationError

# Every reason a job stops for an agent, and where its resume picks up, per kind of job. A
# resolved conflict is checked like any merge; an `error` starts over, since nothing after it can
# be trusted. A `verify timeout` stopped on the merge tree, which the checks step runs the rows on
# again; so does a `target red`, whose rows the target's fix turns green.
RESUME_AT = {
    JobKind.MERGE: {
        "unattributed": CHECKS,
        "no gate": CHECKS,
        "no tests": CHECKS,
        "gate timeout": CHECKS,
        "red": CHECKS,
        "parent red": CHECKS,
        "push_failed": MERGE,
        "error": MERGE_REF,
        "no branch": MERGE_REF,
        "verify timeout": CHECKS,
        "target red": CHECKS,
    },
    JobKind.SYNC: {
        "conflict": "gate",
        "unattributed": "gate",
        "no gate": "gate",
        "no tests": "gate",
        "gate timeout": "gate",
        "red": "gate",
        "parent red": "gate",
        "push_failed": "push",
        "error": "start",
        "no branch": "start",
        "verify timeout": "gate",
        "target red": "gate",
    },
}
# The step a job of each kind begins at and the step its `--push` resumes at.
FIRST_STEP = {JobKind.MERGE: MERGE_REF, JobKind.SYNC: "start"}
PUSH_STEP = {JobKind.MERGE: MERGE, JobKind.SYNC: "push"}


class ResumeStep(Stops):
    def resume(
        self,
        job_id: str,
        own_defect: str | None = None,
        push: bool = False,
        agent: str | None = None,
        token: str | None = None,
        tip_failing: frozenset[str] | None = None,
        base_failing: frozenset[str] | None = None,
    ) -> JobState:
        job = self._job(job_id)
        if job.state != JobState.NEEDS_AGENT:
            raise OperationError(
                f"job {job_id} is {job.state}; only a job waiting for an agent resumes", 409
            )
        lease = self.claims.runtime.get_lease(job.node_id)
        if lease is None or lease.ttl_seconds is None:
            raise OperationError(
                f"job {job_id} is not handed to an agent: take it with "
                f"`tm task start {job.node_id}`",
                409,
            )
        self.claims.own(job.node_id, lease, agent, token)
        reason = str(job.result.get("reason"))
        if own_defect is not None:
            if job.kind == JobKind.SYNC:
                raise OperationError(
                    "a sync has no own defect: resolve it and resume, or release the node", 400
                )
            return self._own_defect(job, own_defect)
        if push:
            if reason != "unattributed":
                raise OperationError("--push answers an unattributed red only", 400)
            if tip_failing is None or base_failing is None:
                raise OperationError(
                    "--push takes the failing test ids of both runs: --tip-failing and "
                    "--base-failing",
                    400,
                )
            stopped = self._push_verdict(job, tip_failing, base_failing)
            if stopped is not None:
                return stopped
        first = FIRST_STEP[job.kind]
        step = PUSH_STEP[job.kind] if push else RESUME_AT[job.kind].get(reason, first)
        dirty = gitops.tracked_changes(Path(job.worktree)) if job.worktree and step != first else []
        if dirty:
            raise OperationError(
                f"the worktree {job.worktree} has tracked changes not committed ({', '.join(dirty)}): "
                "commit them or restore them, then resume",
                409,
            )
        if (
            reason == "conflict"
            and job.worktree
            and not gitops.settled(Path(job.worktree), self._merging(job))
        ):
            raise OperationError(
                f"the merge in {job.worktree} is not committed: resolve every path and commit, "
                "then resume",
                409,
            )
        # Removed only after the compare-and-swap below is won: a resume that loses it must not
        # delete the worktree the winner is building in.
        stale = job.worktree if step == first else None
        if stale:
            job.worktree = None
        job.step = step
        job.state = JobState.RUNNING
        job.result.pop("push_tries", None)
        job.result.pop("push_retried", None)
        job.result["resumed_from"] = {"reason": reason, "base_sha": job.result.get("base_sha")}
        job.result["resumed"] = int(job.result.get("resumed", 0)) + 1
        if not self.jobs.set_state(job, {JobState.NEEDS_AGENT}):
            raise OperationError(f"job {job_id} moved while it was being resumed", 409)
        if stale:
            self._discard(job, Path(stale))
        if push:
            self._ledger_push_on_red(
                job, tip_failing or frozenset(), base_failing or frozenset(), agent
            )
        self.claims.heartbeat(job.node_id)
        if self.detach:
            return self._spawn(job)
        return self.run(job.id)

    def _push_verdict(
        self, job: Job, tip_failing: frozenset[str], base_failing: frozenset[str]
    ) -> JobState | None:
        """The stop an agent's two failing sets settle: the merge's own defect, or the target's
        red; None when the merge fails only some of what the target fails and the push goes on."""
        verdict = gates.attribute(GateRun(1, tip_failing, ""), GateRun(1, base_failing, ""))
        if verdict == "own_defect":
            added = ", ".join(sorted(tip_failing - base_failing))
            return self._own_defect(
                job, f"gate red at the tip, adding {added} (the failing ids the agent gave)"
            )
        if verdict == "red_target":
            which: Literal["main", "parent"] = "main" if self._at_top(job) else "parent"
            gate = self._gate_config(job.repo, which)
            if gate is None:
                raise OperationError(
                    f"repos.{job.repo}.gates.{which} is not configured: set it, then resume", 409
                )
            return self._park_red_target(job, gate, GateRun(1, base_failing, ""))
        return None

    def _ledger_push_on_red(
        self,
        job: Job,
        tip_failing: frozenset[str],
        base_failing: frozenset[str],
        agent: str | None,
    ) -> None:
        ops = self.claims.ops
        ops.ledger_repo.append(
            LedgerEvent(
                actor_id=ops.actor,
                command="push on red",
                target_id=job.node_id,
                payload={
                    "job": job.id,
                    "tip_failing": sorted(tip_failing),
                    "base_failing": sorted(base_failing),
                    "agent": agent,
                },
            )
        )
