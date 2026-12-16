"""The sweep, and what a landing's outcome does to a node."""

import math
import os
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import NamedTuple

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Finding, Job, Node
from taskmanager.core.status import (
    EXITS,
    IN_STEP,
    DecisionEffect,
    DecisionStatus,
    Event,
    FindingSource,
    FindingState,
    JobKind,
    JobState,
    Severity,
    Status,
)
from taskmanager.db.graph_reader import read_graph
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.core import LIVE_JOBS, ClaimsCore, _log, _stop_process
from taskmanager.engine.claims.findings import filed_tips
from taskmanager.engine.config import DEFAULT_BRANCH
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.decisions import (
    chosen_effect,
    open_failed_decision,
    read_decision,
    withdraw_moot_stranded,
)
from taskmanager.engine.decisions.failed import (
    is_stranded,
    last_failed_decision,
    open_stranded_decision,
    stranded_dependents,
)
from taskmanager.engine.gates import RED_TARGET
from taskmanager.engine.operations import OperationError, Operations


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _drop_parked_worktree(ops: Operations, job: Job) -> None:
    """A parked job has no process left to remove the worktree it was stopped in, so expiring it
    drops that worktree and its git registration; a later job cuts its own at a new path."""
    if not job.worktree:
        return
    root = ops.node_repo.db.taskmanager_dir.parent
    try:
        gitops.drop_worktree(
            root / job.repo,
            Path(job.worktree),
            keep_work=False,
            alive=ops.cut_alive,
            own=CutOwner("job", job.id),
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        _log.warning("kept the worktree of job %s at %s: %s", job.id, job.worktree, exc)


def expire_jobs(ops: Operations, jobs: JobRepository, node_id: str) -> int:
    """Ends every live job of `node_id`, inside the caller's transaction: a running job's process
    is stopped and a parked job's worktree dropped once the write commits."""
    live = [j for j in jobs.for_node(node_id) if j.state in LIVE_JOBS]
    for job in live:
        if jobs.expire(job.id, datetime.now(tz=UTC)):
            # Inside a transaction the process and the worktree outlive a rollback of the row.
            if job.state == JobState.NEEDS_AGENT:
                ops.node_repo.db.after_commit(partial(_drop_parked_worktree, ops, job))
            else:
                ops.node_repo.db.after_commit(partial(_stop_process, job))
        jobs.release_branch(job.repo, job.target, job.id)
    return len(live)


class RedTarget(NamedTuple):
    repo: str
    target: str
    sha: str
    slug: str
    # When the oldest landing parked on it.
    since: datetime
    failing: list[str]
    # The parked landings, each held from the end of any step it is in.
    held: list[str]
    existing: Node | None


class ClaimsSweep(ClaimsCore):
    def sweep(self) -> list[str]:
        swept = self.runtime.sweep_expired_leases()
        self.runtime.sweep_expired_reservations()
        # A job whose process died any way at all (OOM kill, session teardown) never ends its
        # own row, so its node would wait out the lease ttl. A command's runner is not the step:
        # its death ends only its job, and the agent holding the step goes on.
        for job in self.jobs.list_jobs(states={JobState.RUNNING}):
            dead = job.pid is not None and _pid_gone(job.pid)
            if dead and job.kind == JobKind.COMMAND:
                job.state = JobState.FAILED
                job.result["error"] = "its runner stopped before the command ended"
                self.jobs.set_state(job, {JobState.RUNNING})
            elif dead and job.node_id not in swept:
                swept.append(job.node_id)
        for node in self.nodes.list_nodes():
            if (
                node.id not in swept
                and node.kind != NodeKind.DECISION
                and Status(node.status) in IN_STEP
                and self.runtime.get_lease(node.id) is None
            ):
                swept.append(node.id)
        for node_id in swept:
            found = self.nodes.get_node(node_id)
            if found is None or found.kind == NodeKind.DECISION:
                continue
            expired = self._expire_jobs(node_id)
            if Status(found.status) in IN_STEP or expired:
                try:
                    self._advance(found, Event.EXPIRED, "lease sweep")
                except OperationError as exc:
                    # One node the lifecycle refuses must not stop every other node's sweep.
                    _log.warning("sweep left %s where it was: %s", node_id, exc)
        self._escalate_red_targets()
        self._reraise_failed_decisions()
        self._reraise_stranded_decisions()
        return swept

    def _reraise_stranded_decisions(self) -> None:
        """Every node still waiting on a set-aside node is blocked by an open decision about it,
        however the edge or the status came about, and no such decision stays open once its
        subject is back. A set-aside node under a set-aside ancestor is covered by the ancestor's
        decision. A refusal is logged and the sweep goes on with the next node."""
        with self.nodes.transaction():
            withdraw_moot_stranded(self.ops)
        about: dict[str, list[Node]] = {}
        for d in self.nodes.list_nodes(NodeKind.DECISION):
            if is_stranded(data := read_decision(d)):
                about.setdefault(str(data.subject), []).append(d)
        snap = self.ops.snapshots.build()
        for node in snap.nodes.values():
            if node.kind == NodeKind.DECISION or node.status not in (
                Status.DEFERRED,
                Status.ABANDONED,
            ):
                continue
            ancestor = node.parent
            while ancestor is not None and snap.nodes[ancestor].status not in EXITS:
                ancestor = snap.nodes[ancestor].parent
            if ancestor is not None:
                continue
            decisions = about.get(node.id, [])
            blocked = {
                b
                for d in decisions
                if d.status == DecisionStatus.OPEN
                for b in self.nodes.get_blocked_by(d.id)
            }
            waiting = [d for d in stranded_dependents(self.ops, node.id) if d not in blocked]
            if not waiting:
                continue
            newest = max(decisions, key=lambda d: (d.created_at, d.id), default=None)
            answered = None
            if (
                newest is not None
                and newest.status == DecisionStatus.ANSWERED
                and chosen_effect(read_decision(newest)) == DecisionEffect.NONE
            ):
                answered = newest
            try:
                open_stranded_decision(
                    self.ops, node.id, Status(node.status), waiting, answered=answered
                )
            except OperationError as exc:
                _log.warning("no decision about the dependents of %s: %s", node.id, exc)

    def _reraise_failed_decisions(self) -> None:
        """A FAILED node the owner holds, whose last failed decision was answered by an option
        that does nothing, asks again: left alone it would be neither offered, held nor awaiting
        a decision. A withdrawn decision is the owner's call and is not asked again."""
        for node in self.nodes.list_nodes():
            if node.kind == NodeKind.DECISION or node.status != Status.FAILED:
                continue
            if node.resume_at is not None or self.runtime.get_lease(node.id) is not None:
                continue
            # A landing block never moves a failed node, so it does not stand in for the ask.
            landing = set(self.nodes.landing_dependencies(node.id))
            if any(
                (dep := self.nodes.get_node(d)) is not None and dep.status == DecisionStatus.OPEN
                for d in self.nodes.get_dependencies(node.id)
                if d not in landing
            ):
                continue
            last = last_failed_decision(self.ops, node.id)
            if last is None or last.status != DecisionStatus.ANSWERED:
                continue
            data = read_decision(last)
            if chosen_effect(data) != DecisionEffect.NONE:
                continue
            open_failed_decision(
                self.ops, node.id, f"{last.id} was answered with nothing done to {node.id}", ""
            )

    def landed(self, node_id: str, report: str, commit: str) -> Status:
        # The gate a failed landing stopped on has now passed on `commit`, which answers its
        # finding; left open, nothing could close it once the node is past its fix step.
        with self.nodes.transaction():
            closed = [
                f.number
                for f in self.nodes.get_findings(node_id)
                if f.source == FindingSource.MERGE and f.state == FindingState.OPEN
            ]
            for number in closed:
                self.nodes.answer_finding(node_id, number, FindingState.CLOSED, commit)
            status = self._advance(
                self.node(node_id), Event.MERGED, "job merge", note=("merge", report)
            )
        for number in closed:
            self._ledger("finding closed", node_id, {"number": number, "answer": commit})
        return status

    def landing_failed(self, node_id: str, finding: str) -> Status:
        # Recorded as a blocking finding, so its fix answers it like any other.
        landing = Finding(
            node_id=node_id,
            source=FindingSource.MERGE,
            severity=Severity.BLOCKING,
            at="merge",
            breaks=finding,
            tip=filed_tips(self, node_id),
        )
        with self.nodes.transaction():
            self.nodes.add_finding(landing)
            return self._advance(
                self.node(node_id),
                Event.OWN_DEFECT,
                "job merge",
                note=("merge", finding),
                evidence=finding,
            )

    def landing_blocked(self, node_id: str, why: str) -> Status:
        """The node goes back to where its merge was claimed from; a condition is not a failure."""
        return self._advance(
            self.node(node_id), Event.RELEASE_BLOCKED, "job merge", note=("merge", why)
        )

    def park(self, node_id: str) -> None:
        """A job stopped for an agent keeps its lease with no ttl, so sweep leaves it alone."""
        self.runtime.park(node_id)

    def count_unresolved(self, node_id: str) -> Status:
        """One step failure for a job an agent took over that stopped again: the job stays
        parked for the next agent, and at the cap the node fails as a release would."""
        with self.nodes.transaction():
            # Read under the write lock: a count read before it can be stale by the time it
            # writes, and two counts below the cap would then carry the node past it unfailed.
            node = self.node(node_id)
            if node.step_failures + 1 >= self.caps.step_failures:
                self._expire_jobs(node_id)
                return self._advance(node, Event.RELEASE, "job stopped again")
            failures = node.step_failures + 1
            self.nodes.save_node(node.model_copy(update={"step_failures": failures}))
        self._ledger("job stopped again", node_id, {"step_failures": failures})
        return Status(node.status)

    def _red_targets(self) -> list[RedTarget]:
        """Every red target some parked landing waits on, however recently it was parked."""
        # One bulk read carries both the nodes and their conditions, so this sweep costs a fixed
        # number of statements regardless of estate size: every claim runs it, and discovery
        # sweeps before every wave.
        data = read_graph(self.nodes.db)
        parked: dict[tuple[str, str, str], list[tuple[str, datetime, list[str]]]] = {}
        for node in data.nodes.values():
            if node.kind == NodeKind.DECISION:
                continue
            if not any(c.needs.startswith(RED_TARGET) for c in data.conditions.get(node.id, [])):
                continue
            marks = [
                j.result["red_target"]
                for j in self.jobs.for_node(node.id)
                if "red_target" in j.result
            ]
            if not marks:
                continue
            mark = marks[-1]
            since = datetime.fromisoformat(str(mark["since"]))
            # A mark parked before marks named their target was parked on the default branch.
            key = (str(mark["repo"]), str(mark.get("target", DEFAULT_BRANCH)), str(mark["sha"]))
            parked.setdefault(key, []).append((node.id, since, list(mark["failing"])))
        found: list[RedTarget] = []
        for (repo, target, sha), entries in parked.items():
            # Main and a container branch can be red at one sha; each needs its own fixer.
            slug = f"red-target-{repo.replace('/', '-')}-{target.replace('/', '-')}-{sha[:12]}"
            # An open decision stored before the repository's `/` was replaced keeps its id.
            existing = self.nodes.get_node(f"decision-{slug}") or self.nodes.get_node(
                f"decision-red-target-{repo}-{target.replace('/', '-')}-{sha[:12]}"
            )
            found.append(
                RedTarget(
                    repo=repo,
                    target=target,
                    sha=sha,
                    slug=slug,
                    since=min(since for _, since, _ in entries),
                    failing=entries[0][2],
                    held=[n for n, _, _ in entries],
                    existing=existing,
                )
            )
        return found

    def _red_target_decision_after(self) -> timedelta:
        return timedelta(seconds=self.config.red_target_decision_after)

    def red_targets_due(
        self, now: datetime | None = None, targets: list[RedTarget] | None = None
    ) -> list[RedTarget]:
        """The red targets that have held landings longer than red_target_decision_after and have
        no decision yet: the ones whose fixer still has to be asked for. `targets` is a read the
        caller already made."""
        at = now or datetime.now(tz=UTC)
        return [
            t
            for t in (self._red_targets() if targets is None else targets)
            if t.existing is None and at - t.since >= self._red_target_decision_after()
        ]

    def red_target_deadlines(self) -> list[datetime]:
        """When each red target still without a decision falls due."""
        return [
            t.since + self._red_target_decision_after()
            for t in self._red_targets()
            if t.existing is None
        ]

    def _escalate_red_targets(self) -> list[str]:
        """One decision per red target that has held landings longer than
        red_target_decision_after, blocking every landing it holds, a landing parked since it was
        raised included; a refusal is logged, never raised, since every claim sweeps first."""
        opened: list[str] = []
        now = datetime.now(tz=UTC)
        targets = self._red_targets()
        for t in self.red_targets_due(now, targets):
            try:
                opened.append(
                    self.ops.add_decision(
                        f"{t.target} of {t.repo} is red at {t.sha[:12]} and {len(t.held)} "
                        f"landing(s) wait on it: who fixes {t.target}?",
                        slug=t.slug,
                        context=f"Failing on {t.target} and at every parked landing:\n"
                        + "\n".join(t.failing),
                        options=[
                            f"fixed|{t.target} is fixed; the parked landings retry on their own",
                            f"investigate|Someone investigates the red {t.target}",
                        ],
                        blocks=t.held,
                    )
                )
            except OperationError as exc:
                _log.warning("red %s of %s at %s not escalated: %s", t.target, t.repo, t.sha, exc)
        for t in targets:
            if (
                t.existing is None
                or t.existing.status != DecisionStatus.OPEN
                or now - t.since < self._red_target_decision_after()
            ):
                continue
            unlinked = [n for n in t.held if t.existing.id not in self.nodes.get_dependencies(n)]
            try:
                if unlinked:
                    self.ops.link_decision(t.existing.id, add=unlinked)
            except OperationError as exc:
                _log.warning("red %s of %s at %s not escalated: %s", t.target, t.repo, t.sha, exc)
        return opened

    def gate_over_budget(
        self,
        repo: str,
        gate: str,
        sha: str,
        seconds: float,
        budget: int,
        slowest: list[tuple[str, float]],
    ) -> str | None:
        """One decision per tip sha whose green gate ran past its budget, while none of that
        gate is open, blocking nothing: the landing pushes either way. A refusal is logged, never
        raised, since the landing already passed its gate."""
        slug = f"gate-budget-{repo.replace('/', '-')}-{gate}-"
        if any(
            d.id.startswith(f"decision-{slug}")
            for d in self.nodes.list_nodes(NodeKind.DECISION, DecisionStatus.OPEN)
        ):
            return None
        try:
            return self.ops.add_decision(
                f"The {gate} gate on {repo} took {seconds:.1f} s against its budget of {budget} s; "
                "cut the slowest tests or raise the budget?",
                slug=f"{slug}{sha[:12]}",
                context="The slowest tests:\n" + "\n".join(f"{s:.1f} s {i}" for i, s in slowest),
                options=[
                    "cut|Cut the slowest tests|a task cuts them; landings continue",
                    f"raise|Raise the budget|tm config set repos.{repo}.gates.{gate}.budget"
                    + f" {math.ceil(seconds)}",
                ],
            )
        except OperationError as exc:
            _log.warning("the %s gate of %s at %s is over budget: %s", gate, repo, sha, exc)
            return None

    def _expire_jobs(self, node_id: str) -> int:
        return expire_jobs(self.ops, self.jobs, node_id)
