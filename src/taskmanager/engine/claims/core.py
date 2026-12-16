"""The claims base: the stores a claim reads, and the lease, ledger and lifecycle helpers every step shares."""

import logging
import os
import signal
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Protocol, Self

from dishka import Container

from taskmanager.core import lifecycle
from taskmanager.core.enums import CONTAINERS, NodeKind, RelationType
from taskmanager.core.lifecycle import Caps, LifecycleError
from taskmanager.core.models import (
    Condition,
    Job,
    Lease,
    LedgerEvent,
    Node,
    NodeRelation,
    NodeVerification,
)
from taskmanager.core.status import Action, Event, JobKind, JobState, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.utils import job_process_alive
from taskmanager.di.container import create_container
from taskmanager.engine.conditions import ConditionRunner
from taskmanager.engine.config import ConfigStore, ProjectConfig
from taskmanager.engine.decisions import open_failed_decision
from taskmanager.engine.harnesses import HARNESSES
from taskmanager.engine.operations import OperationError, Operations
from taskmanager.engine.operations.core import lease_live
from taskmanager.engine.routing import BUILTIN_PROFILES, TIERS
from taskmanager.engine.snapshot import SnapshotBuilder, apply_cycle, roll_up_ancestors
from taskmanager.engine.validation import Refusal, validate

LIVE_JOBS = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})
# The reason a merge job ends with when its merge conflicts: the next claim syncs the target into
# the branch, where the sync's agent resolves it.
TARGET_MOVED = "target moved"


# (source, base, carrier): see ClaimsSync._sync_pairs.
SyncPair = tuple[str, str, str]
# (source ref, branch, repository, gate): `gate` runs the repository's `parent` gate on the merge.
SyncUnit = tuple[str, str, str, bool]


_log = logging.getLogger(__name__)


_STALLED = "max_step_failures steps in a row ended without progress"


_UNFINISHED_INVESTIGATION = "its investigation ended without closing"


# Prefixes the notes an investigation writes, so a later failed decision can quote them.
_INVESTIGATION_NOTE = "investigation: "


_FAILED_BECAUSE: dict[Event, str] = {
    Event.REJECT: "its review rejected it with no fix round left",
    Event.OWN_DEFECT: "its landing failed on its own defect with no merge fix left",
    Event.RELEASE: _STALLED,
    Event.EXPIRED: _STALLED,
}


@dataclass(frozen=True)
class DecisionSpec:
    question: str
    # Each option is "key|Label|description|effect", the `tm decision add --option` syntax.
    options: list[str] = field(default_factory=list)
    recommend: str | None = None


@dataclass(frozen=True)
class Blocker:
    depends: list[str] = field(default_factory=list)
    decision: DecisionSpec | None = None
    condition: Condition | None = None


class UnknownHarness(ValueError):
    pass


def require_harness(harness: str, config: ProjectConfig) -> None:
    known = sorted({*BUILTIN_PROFILES, *HARNESSES, *config.harnesses})
    if harness not in known:
        raise UnknownHarness(
            f"unknown harness {harness!r} (known profiles: {', '.join(known)}); "
            f"map its tiers with `tm config set harnesses.{harness}.models.<{'|'.join(TIERS)}>`"
        )


class MergeJobs(Protocol):
    def start_merge(self, node_id: str) -> str: ...

    def start_sync(self, node_id: str, units: list[SyncUnit]) -> str: ...


class _UnmovedBranches:
    """Branch facts for writes that change neither `merge` nor the parent, where the
    branch-base rule cannot fire."""

    def branch_exists(self, node_id: str) -> bool:
        return False

    def base_matches(self, node_id: str, new_target: str, new_top: str) -> bool:
        return True


def _nothing() -> None:
    return None


def _stop_process(job: Job) -> None:
    """Stops the detached process running `job`, with its git children or its command, so a job
    expired under it cannot push or keep heartbeating a lease it no longer owns."""
    if job.pid is None or job.pid == os.getpid():
        return
    try:
        if job_process_alive(job.id, job.pid):
            os.killpg(job.pid, signal.SIGTERM)
    except OSError as exc:
        _log.warning("could not stop job %s (pid %s): %s", job.id, job.pid, exc)


class ClaimsCore:
    def __init__(
        self,
        root: Path,
        config: ProjectConfig,
        ops: Operations,
        jobs: JobRepository,
        snapshots: SnapshotBuilder,
        conditions: ConditionRunner,
    ) -> None:
        self.root = root
        self.config = config
        self.ops = ops
        self.nodes = ops.node_repo
        self.runtime = ops.runtime_repo
        self.jobs = jobs
        self.snapshots = snapshots
        self.conditions = conditions
        # Set by the landing engine when it is built: it needs these claims to move nodes.
        self.landing: MergeJobs | None = None
        self._container: Container | None = None
        self.caps = Caps(
            fix_rounds_task=config.max_fix_rounds.task,
            fix_rounds_container=config.max_fix_rounds.container,
            merge_attempts=config.max_merge_attempts,
            step_failures=config.max_step_failures,
            investigations=config.max_investigations,
        )

    @classmethod
    def open(
        cls, root: Path, config: ProjectConfig | None = None, actor: str | None = None
    ) -> Self:
        container = create_container(root)
        db = container.get(DatabaseManager)
        ops = container.get(Operations)
        if actor is not None:
            ops = ops.with_actor(actor)
        cfg = config or ConfigStore(root).project()
        jobs = JobRepository(db)
        cache = CacheRepository(db)
        claims = cls(
            root,
            cfg,
            ops,
            jobs,
            SnapshotBuilder(ops.node_repo, ops.runtime_repo, jobs),
            ConditionRunner(
                root,
                ops.node_repo,
                cache,
                ops.ledger_repo,
                cfg.condition_ttl,
                cfg.condition_timeout,
                ops.actor,
            ),
        )
        claims._container = container
        return claims

    def close(self) -> None:
        """Closes the container `open` built, with the database manager it holds."""
        container, self._container = self._container, None
        if container is not None:
            container.close()

    def node(self, node_id: str) -> Node:
        found = self.nodes.get_node(node_id)
        if found is None:
            # Imported here: archive imports this module.
            from taskmanager.engine.archive import missing_node_error

            raise missing_node_error(self.root, node_id)
        if found.kind == NodeKind.DECISION:
            raise OperationError(f"'{node_id}' is a decision; use `tm decision`", 400)
        return found

    @staticmethod
    def is_container(node: Node) -> bool:
        return node.kind in CONTAINERS

    def branch_of(self, node_id: str) -> str:
        return self.ops.branch_of(self.node(node_id).id)

    def target_of(self, node_id: str, repo: str | None = None) -> str:
        """The branch `node_id` lands on: its parent's branch, or its chain's top branch."""
        return self.ops.target_of(self.node(node_id).id, repo)

    def target_ref(self, node_id: str, repo: str | None = None) -> str:
        return self.ops.target_ref(self.node(node_id).id, repo)

    def verification_rows(
        self, node_id: str
    ) -> tuple[list[NodeVerification], dict[str, str | None]]:
        """The rows a landing of `node_id` runs: `tm verify run` reads the same set."""
        return self.ops.verification_set(node_id)

    def repos_of(self, node_id: str) -> list[str]:
        return self.ops.repos_of(self.node(node_id).id, self.config.repo_order)

    def squash_subject(self, node_id: str, repo: str) -> str:
        """The subject of the one commit a container's landing puts on its target in `repo`: a
        spec's `commit` frontmatter, a string or one subject per repository."""
        node = self.node(node_id)
        commit = node.frontmatter.get("commit") if node.kind == NodeKind.SPEC else None
        if isinstance(commit, dict):
            commit = commit.get(repo)
        return str(commit) if commit else f"{node.id}: {node.title}"

    def ttl_for(self, action: Action) -> int:
        return self.config.lease_ttl_for(action)

    @staticmethod
    def live(lease: Lease) -> bool:
        return lease_live(lease)

    def _held(
        self,
        node_id: str,
        statuses: tuple[Status, ...],
        agent: str | None,
        token: str | None,
    ) -> tuple[Node, Lease]:
        node = self.node(node_id)
        if Status(node.status) not in statuses:
            wanted = " or ".join(statuses)
            raise OperationError(f"{node_id} is {node.status}; this closes {wanted}", 409)
        lease = self.runtime.get_lease(node_id)
        if lease is None:
            raise OperationError(f"{node_id} holds no lease: it was swept or released", 409)
        self.own(node_id, lease, agent, token)
        return node, lease

    def own(self, node_id: str, lease: Lease, agent: str | None, token: str | None) -> None:
        """The claim's token closes only its own live step: an agent whose lease expired and was
        claimed again must not close its successor's. A command that passes renews the lease."""
        if token is None:
            raise OperationError(
                f"{node_id} is held under a claim: pass --agent <name> --token <token> from it",
                409,
            )
        if agent is not None and (lease.agent_id != agent or not self.live(lease)):
            raise OperationError(
                f"{agent} holds no live lease on {node_id}; {lease.agent_id} does", 409
            )
        if lease.token != token or not self.live(lease):
            raise OperationError(
                f"token {token} holds no live lease on {node_id}: another claim holds it now",
                409,
            )
        self.runtime.heartbeat(node_id)

    def _still_held(self, node_id: str, held: Lease, agent: str | None, token: str | None) -> None:
        """The claim `_held` saw is still the node's lease: it was read before the write lock, and
        a lease that lapsed since may belong to a successor, whose row and locks this write would
        overwrite."""
        current = self.runtime.get_lease(node_id)
        if current is None:
            raise OperationError(f"{node_id} holds no lease: it was swept or released", 409)
        if current.token != held.token:
            raise OperationError(
                f"{node_id} was claimed again while this step closed: another claim holds it now",
                409,
            )
        self.own(node_id, current, agent, token)

    def _ledger(self, command: str, node_id: str, payload: dict[str, Any]) -> None:
        self.ops.ledger_repo.append(
            LedgerEvent(
                actor_id=self.ops.actor, command=command, target_id=node_id, payload=payload
            )
        )

    def note(self, node_id: str, key: str, text: str) -> None:
        """Appends a timestamped entry to `node_id:key`, keeping what earlier entries said."""
        self.ops.append_entry(node_id, key, text)

    def declare(
        self,
        node_id: str,
        paths: list[str],
        agent: str | None = None,
        token: str | None = None,
        shared: bool = False,
    ) -> list[str]:
        """Adds the keys `paths` write to those the implement or fix step holding `node_id`
        declares, locking them, shared when `shared`; returns every key the node now declares."""
        self._held(node_id, (Status.IMPLEMENTING, Status.FIXING), agent, token)
        return self.ops.declare_files(node_id, paths, shared)

    def known_repos(self) -> list[str]:
        """Every repository the estate names that is cloned under the root."""
        names = [
            *self.config.repo_order,
            *self.config.repos,
            *(n.target_repo for n in self.nodes.list_nodes() if n.target_repo),
        ]
        return [r for r in dict.fromkeys(names) if (self.root / r / ".git").exists()]

    def _advance(
        self,
        node: Node,
        event: Event,
        command: str,
        *,
        verdict: str | None = None,
        note: tuple[str, str] | None = None,
        blocker: Blocker | None = None,
        evidence: str = "",
        holding: tuple[Lease, str | None, str | None] | None = None,
        reason: str | None = None,
    ) -> Status:
        try:
            nxt = lifecycle.advance(self.snapshots.cycle(node), event, self.caps)
        except LifecycleError as exc:
            raise OperationError(str(exc), 409) from exc
        after = apply_cycle(node, nxt)
        if verdict is not None:
            after = after.model_copy(update={"verdict": verdict})
        with self.nodes.transaction():
            if holding is not None:
                self._still_held(node.id, *holding)
            self.nodes.save_node(after)
            # Every event that moves a node ends the step its lease was for, and the commands
            # that step runs detached.
            self.runtime.release_lease(node.id)
            self._end_commands(node.id)
            if note is not None:
                self.note(node.id, *note)
            if blocker is not None:
                self._write_blocker(node.id, blocker)
            # A node owing an investigation is not the owner's yet; an investigation that hands
            # back wrote its own question.
            asked = blocker is not None and blocker.decision is not None
            if (
                nxt.status == Status.FAILED
                and node.status != Status.FAILED
                and lifecycle.next_action(nxt) is None
                and not asked
            ):
                if reason is None and node.status == Status.INVESTIGATING:
                    reason = _UNFINISHED_INVESTIGATION
                elif reason is None:
                    reason = _FAILED_BECAUSE.get(event, "its step failed")
                open_failed_decision(
                    self.ops, node.id, reason, self._with_investigation(node.id, evidence)
                )
            roll_up_ancestors(self.ops, node.id)
        self._ledger(
            command, node.id, {"event": event.value, "from": node.status, "to": nxt.status}
        )
        return nxt.status

    def _end_commands(self, node_id: str) -> None:
        """Expires each command job still running on `node_id`; its runner is stopped once the
        caller's write commits, since a rollback keeps the job running."""
        running = [
            j
            for j in self.jobs.for_node(node_id)
            if j.kind == JobKind.COMMAND and j.state == JobState.RUNNING
        ]
        for job in running:
            self.jobs.set_state(job.model_copy(update={"state": JobState.EXPIRED}), {job.state})
            self.nodes.db.after_commit(partial(_stop_process, job))

    def _with_investigation(self, node_id: str, evidence: str) -> str:
        found = [
            f"{n.text.removeprefix(_INVESTIGATION_NOTE)}"
            for n in self.nodes.get_notes(node_id)
            if n.text.startswith(_INVESTIGATION_NOTE)
        ]
        if not found:
            return evidence
        return "\n\n".join([evidence, "Already investigated:", *found]).strip()

    def _write_blocker(self, node_id: str, blocker: Blocker) -> None:
        for dep in blocker.depends:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=node_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                )
            )
        if blocker.decision is not None:
            spec = blocker.decision
            self.ops.add_decision(
                spec.question,
                options=spec.options,
                recommend=spec.recommend,
                raised_by=node_id,
                blocks=[node_id],
            )
        if blocker.condition is not None:
            self.nodes.add_condition(blocker.condition.model_copy(update={"node_id": node_id}))

    def _check_edges(self, node_id: str, depends: list[str]) -> None:
        missing = [d for d in depends if self.nodes.get_node(d) is None]
        if missing:
            raise OperationError(f"no node {', '.join(missing)}", 404)
        before = self.snapshots.build()
        after = replace(before, edges=[*before.edges, *((node_id, d) for d in depends)])
        self._refuse(validate(before, after, {node_id}, _UnmovedBranches()))

    @staticmethod
    def _refuse(refusals: list[Refusal]) -> None:
        if refusals:
            raise OperationError("; ".join(r.message for r in refusals), 409)
