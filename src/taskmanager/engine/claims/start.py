"""Claiming a node's next step."""

import functools
import shutil
import sqlite3
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from subprocess import CalledProcessError
from typing import cast
from urllib.parse import quote

from taskmanager.core import lifecycle
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Cycle
from taskmanager.core.lockscope import (
    LockKey,
    LockKeyError,
    declared_paths,
    lock_domain,
    unlocated_keys,
)
from taskmanager.core.models import Lease, LeaseAction, Node
from taskmanager.core.status import (
    IN_STEP,
    Action,
    ConditionStage,
    Event,
    JobKind,
    JobState,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.runtime_repo import describe_conflicts, lock_row, row_key
from taskmanager.engine import gates, selection
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.close import reads_hash
from taskmanager.engine.claims.codegraph import CODEGRAPH_INIT_TIMEOUT, codegraph_lines
from taskmanager.engine.claims.core import MergeJobs, UnknownHarness, _log, require_harness
from taskmanager.engine.claims.findings import ClaimsFindings
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.claims.sweep import ClaimsSweep
from taskmanager.engine.claims.sync import ClaimsSync
from taskmanager.engine.claims.worktrees import ClaimsWorktrees
from taskmanager.engine.decisions import open_failed_decision
from taskmanager.engine.operations import OperationError
from taskmanager.engine.routing import model_for, resolve
from taskmanager.engine.selection.holds_before import parked_job_decisions
from taskmanager.engine.snapshot import (
    apply_cycle,
    released_waits,
    roll_up_ancestors,
    with_cycle,
)
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.engine.verification import TreeIndexError, indexed_tree


class ClaimsStart(ClaimsWorktrees, ClaimsSweep, ClaimsSync, ClaimsFindings):
    def _locked_files(self, node: Node, action: Action | None, snap: Snapshot) -> list[LockKey]:
        """The same union a claim locks and the display's `files_conflict` reads: one walk over
        the snapshot, through `SnapshotBuilder.lock_set`, so the two can never drift apart."""
        if action not in (Action.IMPLEMENT, Action.FIX):
            return []
        return self.snapshots.lock_set(node.id, snap)

    def blocked_reason(self, node: Node, snap: Snapshot, action: Action | None) -> str | None:
        """Why `node` cannot be claimed now, the first reason in claimability order; None when
        it can. `engine.selection` holds the graph rules, read only from `snap`'s one bulk read;
        a condition needs a command run, which only this live check can do, between the rules
        that must block ahead of it and the ones (starting with "no next action") that don't.
        Last, once every rule lets the node through, the claim's own key check, so discovery never
        offers a claim that check refuses."""
        reason = selection.blocked_reason_before_condition(node, snap, action)
        if reason is not None:
            return reason
        reason = self._condition_reason(node, snap, action)
        if reason is not None:
            return reason
        reason = selection.blocked_reason_after_condition(
            node, snap, action, repo_order=self.config.repo_order
        )
        if reason is not None:
            return with_cycle(snap, node.id, reason)
        return self._unlocated_reason(node, action)

    def gate_unproved(self, node: Node, snap: Snapshot) -> str | None:
        """Why the first claim under `node`'s spec waits: a repository the spec names has no
        baseline of its main gate that ran tests at a commit its target's head contains. None
        once any task under the spec has been claimed, for a node under no spec, and for a
        repository with no main gate that names failures, which `ungated_reason` holds."""
        spec = node.id if node.kind == NodeKind.SPEC else selection._ancestor_spec(snap, node.id)
        if spec is None:
            return None
        tasks = [d for d in snap.counted_descendants(spec) if snap.nodes[d].kind == NodeKind.TASK]
        if any(snap.status(d) != Status.READY for d in tasks):
            return None
        cache = CacheRepository(self.nodes.db)
        for repo in selection.repos_of(snap, spec, self.config.repo_order):
            gate = self.config.repo(repo).gates.get("main")
            if gate is None or not gate.names_failures():
                continue
            repo_dir = self.root / repo
            # A top branch not created yet is cut from the default branch by the first landing.
            head = gitops.rev_parse(
                repo_dir, self.ops.top_ref(repo, self.ops.landing_branch(spec, repo))
            ) or gitops.rev_parse(repo_dir, self.ops.top_ref(repo, self.ops.default_branch(repo)))
            cone = self.sparse_dirs(spec, repo)
            if not head or not gates.proved(cache, repo_dir, repo, gate, cone, head):
                return (
                    f"gate unproved on {repo} {self.target_of(spec, repo)}: "
                    f"run tm gate run {repo} --spec {spec}"
                )
        return None

    def _condition_reason(self, node: Node, snap: Snapshot, action: Action | None) -> str | None:
        data = snap.graph_data()
        stages = [
            ConditionStage.CLAIM,
            *([ConditionStage.MERGE] if action == Action.MERGE else []),
        ]
        for stage in stages:
            # A node with none of this stage's conditions is met by definition: skip the runner
            # (which would run any stale one's command) rather than call it for nothing.
            if not any(c.stage == stage for c in data.conditions.get(node.id, [])):
                continue
            unmet = self.conditions.unmet(node.id, stage)
            if unmet:
                return f"condition unmet: {unmet[0].needs}"
        return None

    def next_step(self, node: Node, snap: Snapshot) -> tuple[Action | None, str | None]:
        """The action a claim would take now, and the model it would name."""
        return selection.next_step(node, snap, self.config.models)

    def start(
        self,
        node_id: str,
        agent: str,
        session: str,
        ttl: int | None = None,
        worktree_dir: Path | None = None,
        harness: str | None = None,
    ) -> ClaimResult:
        harness = harness or self.config.harness
        try:
            require_harness(harness, self.config)
        except UnknownHarness as exc:
            raise OperationError(str(exc), 400) from exc
        # The discovery that chose this node is answered whatever the claim's outcome.
        try:
            self.node(node_id)
            self.sweep()
            result = self._start(node_id, agent, session, ttl, worktree_dir, harness)
            if result.token:
                self.runtime.set_claim_ready(node_id, result.token)
            return result
        except OperationError as exc:
            self._count_refusal(node_id, exc)
            raise
        finally:
            self._unreserve(node_id, sys.exception())

    def _unreserve(self, node_id: str, claim_error: BaseException | None = None) -> None:
        """The reservation lapses on its own, so a failed delete must not replace the claim's
        result or its error."""
        try:
            self.runtime.unreserve(node_id)
        except sqlite3.Error as exc:
            # The claim's own lock timeout is already the one line the CLI prints.
            if isinstance(claim_error, sqlite3.OperationalError):
                return
            print(
                f"could not delete the reservation of {node_id}: {exc}; it lapses on its own",
                file=sys.stderr,
            )

    def _start(
        self,
        node_id: str,
        agent: str,
        session: str,
        ttl: int | None,
        worktree_dir: Path | None,
        harness: str,
    ) -> ClaimResult:
        node = self.node(node_id)
        handed = self._hand_over(node, agent, session, ttl, harness)
        if handed is not None:
            return handed
        snap = self.snapshots.build()
        cycle = self.snapshots.cycle(node)
        action = lifecycle.next_action(cycle)
        reason = (
            self.blocked_reason(node, snap, action)
            or selection.ungated_reason(
                selection.repos_of(snap, node.id, self.config.repo_order),
                selection.gated_repos(self.config),
            )
            or self.gate_unproved(node, snap)
        )
        if reason is not None or action is None:
            return ClaimResult(Action.BLOCKED, reason)
        # A FAILED node has no branch to sync, and a sync job there could never end.
        pairs = [] if action == Action.INVESTIGATE else self._sync_pairs(node.id, snap)
        units = self.sync_units(pairs) if pairs else []
        # The node's own branch goes last: it takes its target in after the bases above it caught
        # up. A container whose code is on its target already has nothing to take in.
        if self.is_container(node) and action in (Action.REVIEW, Action.MERGE):
            units += [] if node.on_target else self.own_target_units(node.id)
        own = self.own_sync_unit(node.id)
        units += [own] if own else []
        if units:
            # A dependency landed below a branch this node builds on, the node's own branch
            # lacks what its base gained while it waited, or a container's target moved past its
            # branch: that branch catches up before any step starts on it, never after.
            job = self._merge_jobs().start_sync(node.id, units)
            branches = ", ".join(dict.fromkeys(branch for _, branch, _, _ in units))
            return ClaimResult(Action.BLOCKED, f"syncing {branches}", job=job)
        return self._claim(node, cycle, action, agent, session, ttl, worktree_dir, snap, harness)

    def _count_refusal(self, node_id: str, exc: OperationError) -> None:
        """A claim refused with an error counts as the failed step a release would, so a refusal
        that repeats reaches max_step_failures instead of being offered again for ever. An
        investigation is never spent by a refusal, and a node already in a step is not this
        claim's to move."""
        with self.nodes.transaction():
            node = self.nodes.get_node(node_id)
            if node is None or node.kind == NodeKind.DECISION or Status(node.status) in IN_STEP:
                return
            try:
                cycle = self.snapshots.cycle(node)
                action = lifecycle.next_action(cycle)
                if action is None or action == Action.INVESTIGATE:
                    return
                refused = lifecycle.advance(lifecycle.claim(cycle), Event.RELEASE, self.caps)
            except lifecycle.LifecycleError:
                return
            self.nodes.save_node(apply_cycle(node, refused))
            if refused.status == Status.FAILED and lifecycle.next_action(refused) is None:
                open_failed_decision(
                    self.ops, node_id, "its claim was refused too many times", f"{exc}"
                )
            roll_up_ancestors(self.ops, node_id)
        self._ledger(
            "claim refused",
            node_id,
            {
                "error": str(exc),
                "from": node.status,
                "to": refused.status,
                "step_failures": refused.step_failures,
            },
        )

    def _refusal_run(self, node_id: str) -> int:
        """The refusals since the node's last claim that held: the part of its step_failures a
        passing claim clears, which a release's own count is not."""
        run = 0
        before_start = 0
        for event in self.ops.ledger_repo.events_of([node_id]).get(node_id, []):
            if event.command == "claim refused":
                run += 1
            elif event.command == "task start":
                before_start, run = run, 0
            elif event.command == "task start undone":
                run = before_start
        return run

    def _hand_over(
        self, node: Node, agent: str, session: str, ttl: int | None, harness: str
    ) -> ClaimResult | None:
        """A job stopped for an agent is handed, with its lease, to whoever claims its node."""
        job = next(
            (j for j in self.jobs.for_node(node.id) if j.state == JobState.NEEDS_AGENT), None
        )
        lease = self.runtime.get_lease(node.id)
        if job is None or lease is None or lease.ttl_seconds is not None:
            return None
        action = Action.MERGE if job.kind == JobKind.MERGE else Action.SYNC
        decisions = parked_job_decisions(self.snapshots.build(), node.id, job)
        if decisions:
            return ClaimResult(Action.BLOCKED, f"awaiting decision {', '.join(decisions)}")
        route = model_for(action, node, 0, self.config.models)
        model = resolve(route, harness, self.config)
        token = uuid.uuid4().hex
        ttl = ttl or self.ttl_for(action)
        if not self.runtime.take_over(node.id, agent, session, ttl, route, token):
            return ClaimResult(Action.BLOCKED, f"job {job.id} was handed to another agent first")
        self._ledger("job handover", node.id, {"job": job.id, "agent": agent})
        if action == Action.SYNC:
            branch, base = job.target, str(job.result.get("source", job.target))
        else:
            branch, base = self.branch_of(node.id), job.target
        return ClaimResult(
            action,
            None,
            model,
            route,
            self._model_note(route, model, harness),
            job.id,
            [job.repo],
            branch,
            base,
            job.worktree,
            {job.repo: job.worktree} if job.worktree else {},
            token,
            {job.repo: base},
            {job.repo: self.config.remote(job.repo)},
            sparse=self.cones_in({job.repo: job.worktree} if job.worktree else {}),
        )

    def _claim(
        self,
        node: Node,
        cycle: Cycle,
        action: Action,
        agent: str,
        session: str,
        ttl: int | None,
        worktree_dir: Path | None,
        snap: Snapshot,
        harness: str,
    ) -> ClaimResult:
        refusals = min(self._refusal_run(node.id), node.step_failures)
        claimed = lifecycle.claim(cycle)
        after = apply_cycle(node, claimed)
        route = model_for(
            action,
            after,
            lifecycle.fix_round(claimed),
            self.config.models,
            sensitive=cycle.sensitive,
        )
        model = resolve(route, harness, self.config)
        lease = Lease(
            task_id=node.id,
            agent_id=agent,
            session_id=session,
            branch_name=self.branch_of(node.id),
            ttl_seconds=ttl or self.ttl_for(action),
            action=cast(LeaseAction, action),
            review_hash=self._findings_hash(node.id) if action == Action.REVIEW else None,
            route=route,
            investigate_hash=(
                reads_hash(self.nodes, node) if action == Action.INVESTIGATE else None
            ),
        )
        files = self._locked_files(node, action, snap)
        domain = lock_domain(snap, node.id, action) if files else ""
        locks = [lock_row(domain, key, node.id) for key in files]
        outcome = self.runtime.claim(lease, locks, after)
        if not outcome:
            why = describe_conflicts(locks, outcome.held) or "another claim moved it first"
            return ClaimResult(Action.BLOCKED, f"{node.id} not started: {why}")
        freed = (
            released_waits(snap).get(node.id) if action in (Action.IMPLEMENT, Action.FIX) else None
        )
        self._ledger(
            "task start",
            node.id,
            {
                "action": action.value,
                "agent": agent,
                "from": node.status,
                "route": route,
                "model": model,
                "harness": harness,
                **(
                    {
                        "released_holds": [
                            {"holder": freed.holder, "key": freed.key, "cycle": list(freed.cycle)}
                        ]
                    }
                    if freed is not None
                    else {}
                ),
            },
        )
        try:
            begun = self._begin(after, action, worktree_dir, lease.token)
            held = self.runtime.get_lease(node.id)
            if held is None or held.token != lease.token:
                # The checkout outlived its claim: a release or a sweep took the step back, so the
                # node belongs to whoever holds it now and this late start hands out nothing.
                return ClaimResult(
                    Action.BLOCKED, "the claim was released while its worktree was cut"
                )
            if begun.worktree is not None:
                self.runtime.set_worktree(node.id, lease.token, begun.worktree)
            if refusals:
                self.nodes.save_node(
                    self.node(node.id).model_copy(
                        update={"step_failures": node.step_failures - refusals}
                    )
                )
        except (OperationError, CalledProcessError, OSError, ValueError, sqlite3.Error) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            message = f"claim of {node.id} undone: {detail}".strip()
            try:
                self._unclaim(node, lease.token)
            except (OperationError, CalledProcessError, OSError, ValueError, sqlite3.Error) as undo:
                raise OperationError(
                    f"claim of {node.id} failed: {detail}".strip()
                    + f"; undoing it failed too ({undo}) and the node still holds the lease:"
                    f" tm task release {node.id} --agent {agent} --token {lease.token}",
                    409,
                ) from exc
            raise OperationError(message, 409) from exc
        own = declared_paths(files)
        if action == Action.REVIEW:
            lines = self._review_index(begun)
        else:
            lines = self._codegraph(own, begun.worktrees, snap, domain)
        return replace(
            begun,
            model=model,
            route=route,
            model_note=self._model_note(route, model, harness),
            token=lease.token,
            codegraph=lines,
            uncommitted=self._uncommitted(begun.worktrees),
        )

    def _unlocated_reason(self, node: Node, action: Action | None) -> str | None:
        """Why the task's own keys cannot be claimed: one the grammar refuses, or one that names
        nothing in its file in any tree it is located in and is no new name its parent allows."""
        if action not in (Action.IMPLEMENT, Action.FIX):
            return None
        try:
            held = self.nodes.declared_keys(node.id, strict=True)
        except LockKeyError as exc:
            return f"{node.id}: {exc}"
        if self.is_container(node) or all(k.key.kind == "file" for k in held):
            return None
        repo = self.repos_of(node.id)[0]
        repo_dir = self.root / repo
        trees = [
            functools.partial(gitops.show, repo_dir, ref)
            for ref in self._located_refs(node.id, repo)
        ]
        problems = unlocated_keys(node.id, held, *trees)
        return "; ".join(problems) if problems else None

    def _located_refs(self, node_id: str, repo: str) -> list[str]:
        """Where a key may exist: the claim's base, the tip of each of the task's branches (the live
        one and every one a fix after landing retired as `<branch>@<n>`), and the commit each of
        those was cut from. A name the task's own work added locates at a tip before it lands, and
        one it removed locates at a fork point after the branch was continued or recut."""
        base = self._base_text_ref(node_id, repo)
        repo_dir = self.root / repo
        branch = self.branch_of(node_id)
        tips = [gitops.rev_parse(repo_dir, f"refs/heads/{branch}")]
        while retired := gitops.rev_parse(repo_dir, f"refs/heads/{branch}@{len(tips)}"):
            tips.append(retired)
        held = [tip for tip in tips if tip]
        forks = [gitops.fork_point(repo_dir, tip, base) for tip in held]
        return list(dict.fromkeys([base, *held, *(fork for fork in forks if fork)]))

    def _base_text_ref(self, node_id: str, repo: str) -> str:
        """The ref the node's branch is cut from, read without creating it: the nearest container
        branch it lands on that exists, else its top, else the repository's default branch."""
        repo_dir = self.root / repo
        top, parent = node_id, self.ops.landing_parent(node_id)
        while parent:
            ref = f"refs/heads/{self.branch_of(parent)}"
            if gitops.rev_parse(repo_dir, ref):
                return ref
            top, parent = parent, self.ops.landing_parent(parent)
        ref = self.ops.target_ref(top, repo)
        if gitops.rev_parse(repo_dir, ref):
            return ref
        return self.ops.top_ref(repo, self.ops.default_branch(repo))

    @staticmethod
    def _model_note(route: str, model: str | None, harness: str) -> str | None:
        if model is not None:
            return None
        return f"harness default: harnesses.{harness}.models.{route} is unset"

    def _uncommitted(self, worktrees: dict[str, str]) -> dict[str, list[str]]:
        """Each repository's uncommitted paths in the tree handed over, then, by absolute path,
        those of a dead run's tree a sync set aside from it."""
        found = {repo: gitops.uncommitted_paths(Path(path)) for repo, path in worktrees.items()}
        for repo, paths in self.set_aside_changes(worktrees).items():
            found[repo] = [*found[repo], *paths]
        return {repo: paths for repo, paths in found.items() if paths}

    def _codegraph(
        self, own: list[str], worktrees: dict[str, str], snap: Snapshot, domain: str
    ) -> list[str]:
        # `start` swept expired leases before building `snap`, so every lock in it is live.
        locks = snap.graph_data().file_locks
        lines: list[str] = []
        for repo, worktree in worktrees.items():
            if not self.config.repo(repo).codegraph:
                continue
            prefix = f"{repo}:"
            # Another repository's key keeps its prefix, so it never equals a path codegraph
            # prints for this one.
            held: dict[str, dict[str, str]] = {}
            for lock in locks:
                if lock.domain == domain:
                    key = row_key(lock).key
                    held.setdefault(key.path.removeprefix(prefix), {}).setdefault(
                        lock.task_id, str(key).removeprefix(prefix)
                    )
            lines += codegraph_lines(
                self.root / repo,
                Path(worktree),
                [key.removeprefix(prefix) for key in own if key.startswith(prefix)],
                held,
                self.root / ".taskmanager" / "locks" / f"codegraph-{quote(repo, safe='')}.lock",
            )
        return lines

    def _review_index(self, begun: ClaimResult) -> list[str]:
        """One `ready <tree>` per repository: the index of the commit under review, from the cache
        a `codegraph_query` verification reads. Advice only, like `_codegraph`."""
        if shutil.which("codegraph") is None:
            return []
        lines: list[str] = []
        for repo in begun.repos:
            if not self.config.repo(repo).codegraph:
                continue
            repo_dir = self.root / repo
            sha = gitops.rev_parse(repo_dir, begun.branch or "")
            try:
                if not sha:
                    raise TreeIndexError(f"{begun.branch} names no commit in {repo}")
                tree = indexed_tree(self.root, repo_dir, sha, CODEGRAPH_INIT_TIMEOUT)
            except (TreeIndexError, OSError) as exc:
                lines.append(f"unavailable ({exc})")
            else:
                lines.append(f"ready {tree}")
        return lines

    def _begin(
        self, node: Node, action: Action, worktree_dir: Path | None, token: str
    ) -> ClaimResult:
        if action == Action.INVESTIGATE:
            return ClaimResult(action, branch=self.branch_of(node.id), base=self.target_of(node.id))
        branch = self.branch_of(node.id)
        repos = self.step_repos(node, action)
        # The review of a sync an agent resolved after the approve reads that merge alone, in the
        # repositories it moved: the rest of the branch had its review.
        ranges = (
            {repo: [f"{sha}^!" for sha in shas] for repo, shas in node.resync.items()}
            if action == Action.REVIEW
            else {}
        )
        if ranges:
            repos = [repo for repo in repos if repo in ranges]
        # Before any branch moves or tree is cut, so a refused value undoes the claim whole.
        cones = {repo: self.sparse_dirs(node.id, repo) for repo in repos}
        worktree: str | None = None
        worktrees: dict[str, str] = {}
        if action in (Action.IMPLEMENT, Action.FIX):
            worktree, worktrees = self._cut(
                node, repos, worktree_dir, token, fix=action == Action.FIX, cones=cones
            )
        job = self._merge_jobs().start_merge(node.id) if action == Action.MERGE else None
        bases = {repo: self.base_of(node.id, repo) for repo in repos}
        return ClaimResult(
            action,
            None,
            None,
            None,
            None,
            job,
            repos,
            branch,
            bases[repos[0]] if repos else self.target_of(node.id),
            worktree,
            worktrees,
            bases=bases,
            remotes={repo: self.config.remote(repo) for repo in repos},
            sparse=self._sparse_map(action, worktrees, cones),
            ranges=ranges,
        )

    def _merge_jobs(self) -> MergeJobs:
        if self.landing is None:
            raise OperationError("no landing engine is attached to these claims", 500)
        return self.landing

    def _unclaim(self, original: Node, token: str) -> None:
        # A landing job created before the failure would otherwise hold the node forever.
        self._expire_jobs(original.id)
        with self.nodes.transaction():
            held = self.runtime.get_lease(original.id)
            if held is None or held.token != token:
                _log.warning("claim of %s moved on while its cut failed", original.id)
                return
            self.nodes.save_node(original)
            self.runtime.release_lease(original.id)
        self._ledger("task start undone", original.id, {})
