"""How a job stops: its own defect, blocked, needs an agent, or parked on a red target."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from taskmanager.core.models import Condition, Job, LedgerEvent
from taskmanager.core.status import ConditionStage, JobKind, JobState
from taskmanager.engine import conditions, gates
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.core import TARGET_MOVED
from taskmanager.engine.config import Gate
from taskmanager.engine.gates import GateRun
from taskmanager.engine.merge.jobs import Jobs
from taskmanager.engine.selection.holds_before import stop_slug

# Stops no agent clears: only the owner sets a gate, gives it tests, restores a branch or removes
# what refuses every push.
OWNER_STOPS = frozenset({"no gate", "no tests", "no branch", "push_failed"})


class Stops(Jobs):
    def _needs_agent(self, job: Job, reason: str, **detail: str) -> JobState:
        before = job.result.get("resumed_from")
        if not self._end(job, JobState.NEEDS_AGENT, reason=reason, **detail):
            return self._state(job)
        if not job.result.get("resumed"):
            ops = self.claims.ops
            ops.ledger_repo.append(
                LedgerEvent(
                    actor_id=ops.actor,
                    command="job parked",
                    target_id=job.node_id,
                    payload={"job": job.id, "reason": reason},
                )
            )
        if reason in OWNER_STOPS:
            # Asked before the lease is parked: a parked lease with no decision yet would be
            # handed to the next agent that claims the node.
            self._ask_owner_to_clear_stop(job, reason, detail)
            self.claims.park(job.node_id)
            return JobState.NEEDS_AGENT
        self.claims.park(job.node_id)
        if job.result.get("resumed"):
            # Only a stop that repeats the one the agent resumed from is unresolved; a different
            # reason or base is progress, and counting it would fail a node that is moving.
            if before == {"reason": reason, "base_sha": job.result.get("base_sha")}:
                self.claims.count_unresolved(job.node_id)
            return self._state(job)
        return JobState.NEEDS_AGENT

    def _ask_owner_to_clear_stop(self, job: Job, reason: str, detail: dict[str, str]) -> None:
        """A decision holding the node's landing alone, so its other steps go on; the parked
        job is handed to an agent only once it is answered."""
        doing = (
            f"landing {job.node_id} on {job.target}"
            if job.kind == JobKind.MERGE
            else f"syncing {job.result.get('source')} into {job.target} for {job.node_id}"
        )
        ends = [f"{side} run:\n{detail[side]}" for side in ("tip", "base") if side in detail]
        ends += [
            f"{e['command']} exited {e['exit_code']}:\n{e['stderr']}"
            for e in job.result.get("push_errors", [])
        ]
        n = 1
        while self.claims.ops.node_repo.get_node(f"decision-{stop_slug(job.id, n)}") is not None:
            n += 1
        self.claims.ops.add_decision(
            f"Job {job.id} {doing} stopped on {reason}: {detail.get('detail', '')}",
            context="\n\n".join(
                [
                    (
                        f"Answer `fixed` once the cause is gone: the next agent that claims "
                        f"{job.node_id} takes the job and runs the `tm job resume` the stop names."
                    ),
                    f"Log: {self._log(job)}",
                    *ends,
                ]
            ),
            options=[
                "fixed|The cause is fixed|the next landing agent resumes the job",
                "abandon|Abandon the node|the parked job is expired first|abandon",
            ],
            slug=stop_slug(job.id, n),
            blocks_merge=[job.node_id],
        )

    def _own_defect(self, job: Job, finding: str) -> JobState:
        self._remove_worktree(job)
        if not self._end(job, JobState.OWN_DEFECT, finding=finding):
            return self._state(job)
        self.claims.landing_failed(job.node_id, f"{job.repo}: {finding}")
        return JobState.OWN_DEFECT

    def _blocked(self, job: Job, why: str, **extra: Any) -> JobState:
        self._remove_worktree(job)
        if not self._end(job, JobState.CONDITION_UNMET, why=why, **extra):
            return self._state(job)
        self.claims.landing_blocked(job.node_id, f"{job.repo}: {why}")
        return JobState.CONDITION_UNMET

    def _conflict(self, job: Job) -> JobState:
        """A merge job resolves no conflict: the next claim syncs the target into the branch,
        and only a sync hands its conflict to an agent."""
        if job.kind == JobKind.SYNC:
            return self._needs_agent(job, "conflict")
        return self._target_moved(job)

    def _target_moved(self, job: Job) -> JobState:
        self._remove_worktree(job)
        why = f"{job.target} conflicts with {self.claims.branch_of(job.node_id)}; the next claim syncs it"
        if not self._end(job, JobState.CONDITION_UNMET, reason=TARGET_MOVED, why=why):
            return self._state(job)
        self.claims.landing_blocked(job.node_id, f"{job.repo}: {why}")
        return JobState.CONDITION_UNMET

    def _park_red_target(self, job: Job, gate: Gate, base: GateRun) -> JobState:
        sha = str(job.result["base_sha"])
        key = gates.baseline_key(gate, gitops.cone_of(Path(self._require_worktree(job))))
        failing = sorted(base.failing or frozenset())
        remote = self._at_top(job)
        red = job.target
        if remote and not gitops.rev_parse(self._dir(job), self.claims.ops.top_ref(job.repo, red)):
            # A target not created yet was merged from its default branch: that is what is red.
            red = self.claims.ops.default_branch(job.repo)
        gates.clear_red_targets(self.claims.nodes, job.node_id)
        self.claims.nodes.add_condition(
            Condition(
                node_id=job.node_id,
                idx=0,
                needs=f"{gates.RED_TARGET}: {job.repo} {red} at {sha[:12]} fails the "
                f"{len(failing)} test(s) this landing fails",
                command=gates.red_target_command(self.root, job.repo, sha, key, red, remote=remote),
                stage=ConditionStage.MERGE,
            )
        )
        mark = {
            "repo": job.repo,
            "target": red,
            "sha": sha,
            "failing": failing,
            "since": datetime.now(tz=UTC).isoformat(),
        }
        return self._blocked(
            job, f"{red} is red at {sha[:12]} with the same failures", red_target=mark
        )

    def _park_branch_lock(self, job: Job) -> JobState:
        self.claims.nodes.add_condition(
            Condition(
                node_id=job.node_id,
                idx=0,
                needs=f"{conditions.BRANCH_LOCK}: {job.repo} {job.target} is held by another job",
                command=conditions.branch_lock_command(self.root, job.repo, job.target),
                stage=ConditionStage.MERGE,
            )
        )
        return self._blocked(job, f"another job holds the lock of {job.target}")

    def _drop_cleared_waits(self, node_id: str, unmet: list[Condition]) -> None:
        still = {c.idx for c in unmet}
        for cond in self.claims.nodes.get_conditions(node_id):
            if cond.needs.startswith((gates.RED_TARGET, conditions.BRANCH_LOCK)) and (
                cond.idx not in still
            ):
                self.claims.nodes.remove_condition(node_id, cond.idx)
