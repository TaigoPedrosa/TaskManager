"""The claims engine: the only writer of a node's position in the dispatch cycle.

Every verb reads the stored cycle, asks the pure lifecycle rules for the next one, and writes it
with its lease change and the parents' rollup in one state.db transaction.
"""

import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from subprocess import CalledProcessError
from typing import Any, Final, NamedTuple, Protocol, cast
from urllib.parse import quote

from pydantic import ValidationError

from taskmanager.core import lifecycle
from taskmanager.core.enums import CONTAINERS, NodeKind, RelationType
from taskmanager.core.lifecycle import Caps, Cycle, LifecycleError
from taskmanager.core.models import (
    Check,
    Condition,
    FileLock,
    Finding,
    Job,
    Lease,
    LeaseAction,
    LedgerEvent,
    Node,
    NodeRelation,
    Note,
)
from taskmanager.core.status import (
    EXITS,
    IN_STEP,
    Action,
    CheckResult,
    ConditionStage,
    DecisionStatus,
    Event,
    FindingSource,
    FindingState,
    JobKind,
    JobState,
    Outcome,
    Severity,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.graph_reader import read_graph
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import declared_files_of, is_locked_path
from taskmanager.db.utils import job_process_alive
from taskmanager.di.container import create_container
from taskmanager.engine import git as gitops
from taskmanager.engine import selection, sparse
from taskmanager.engine.chains import TOP, meeting, sync_pairs
from taskmanager.engine.conditions import ConditionRunner, is_executable
from taskmanager.engine.config import DEFAULT_BRANCH, ConfigStore, ProjectConfig
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.decisions import (
    open_failed_decision,
    open_stranded_decision,
    stranded_dependents,
)
from taskmanager.engine.doctor import CODEGRAPH_INSTALL, codegraph_index
from taskmanager.engine.gates import RED_TARGET, clear_red_targets
from taskmanager.engine.git import GitManager, cone_of
from taskmanager.engine.harnesses import HARNESSES
from taskmanager.engine.operations import OperationError, Operations
from taskmanager.engine.routing import BUILTIN_PROFILES, TIERS, model_for, resolve
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    apply_cycle,
    roll_up_ancestors,
    stored_status,
    writes_migration,
)
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.engine.validation import Refusal, validate
from taskmanager.engine.verification import (
    TreeIndexError,
    indexed_tree,
    result_line,
    run_in_group,
)

LIVE_JOBS = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})
# (source, base, carrier): see Claims._sync_pairs.
SyncPair = tuple[str, str, str]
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

# Seconds a claim waits on one codegraph call before it reports codegraph unavailable.
CODEGRAPH_TIMEOUT: Final = 120
# Seconds a claim waits on all its codegraph work together: well under the 600 s a runner waits
# for `tm task start`.
CODEGRAPH_BUDGET: Final = 300
# `init -y` took 15 s on a 650-file service and 19 s on a 1,150-file one; the rest is headroom for
# a slower or busier host.
CODEGRAPH_INIT_TIMEOUT: Final = 300
# `codegraph node --symbols-only` lists one symbol per line as "- `name` (kind) ...".
_SYMBOL_LINE = re.compile(r"^- `([^`]+)` \((\w+)\)", re.MULTILINE)
# Its first line ends "used by N files: a.py, b.py", with "+N more" past the eighth, or with
# _NO_USERS.
_USED_BY = re.compile(r"used by \d+ files?: (.+)$")
_NO_USERS: Final = "no other indexed file depends on it"


class CodegraphUnavailable(Exception):
    pass


def _left(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.0)


def _codegraph(*args: str, deadline: float, timeout: float | None = None) -> str:
    limit = min(timeout or CODEGRAPH_TIMEOUT, _left(deadline))
    try:
        run = run_in_group(["codegraph", *args], limit)
    except subprocess.TimeoutExpired as exc:
        raise CodegraphUnavailable(f"{args[0]} timed out after {limit:g} s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodegraphUnavailable(f"{args[0]} could not run ({type(exc).__name__})") from exc
    if run.returncode != 0:
        detail = run.stderr.strip() or run.stdout.strip()
        raise CodegraphUnavailable(
            f"codegraph {args[0]} failed with exit code {run.returncode}: {detail}"
        )
    return run.stdout


@contextmanager
def _exclusive(lock: Path, deadline: float) -> Iterator[None]:
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as held:
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not _left(deadline):
                    raise CodegraphUnavailable("init lock wait timed out") from None
                time.sleep(0.05)
        yield


def _init_once(checkout: Path, lock: Path, deadline: float) -> None:
    """Indexes `checkout` unless it has an index. Claims are separate processes, so the check and
    the init run under one lock: the claim that waits finds the first one's index."""
    if codegraph_index(checkout).is_file():
        return
    with _exclusive(lock, deadline):
        if codegraph_index(checkout).is_file():
            return
        _codegraph("init", "-y", str(checkout), deadline=deadline, timeout=CODEGRAPH_INIT_TIMEOUT)
        if not codegraph_index(checkout).is_file():
            raise CodegraphUnavailable(f"codegraph init left no index in {checkout}")


def _seed_index(checkout: Path, worktree: Path, deadline: float) -> None:
    """codegraph answers a path from the nearest `.codegraph/` above it, so a worktree cut inside
    its checkout would answer from the checkout's tree. The index stores repository-relative
    paths, so a copy synced in the worktree answers for it, in a fraction of a fresh init."""
    if shutil.which("codegraph") is None:
        raise CodegraphUnavailable(f"codegraph is not on PATH; install it: `{CODEGRAPH_INSTALL}`")
    index, seeded = codegraph_index(checkout), codegraph_index(worktree)
    try:
        seeded.parent.mkdir(exist_ok=True)
        # SQLite's backup copies one consistent state even while a codegraph daemon writes.
        with closing(sqlite3.connect(index)) as source, closing(sqlite3.connect(seeded)) as copy:
            source.backup(copy)
    except (OSError, sqlite3.Error) as exc:
        raise CodegraphUnavailable(f"copying {index}: {exc}") from exc
    _codegraph("sync", "--quiet", str(worktree), deadline=deadline)


def _symbols(listing: str) -> list[str]:
    """The symbols a `node --symbols-only` listing names, a method under its class's name as
    `impact` resolves it."""
    names: list[str] = []
    owner = ""
    for name, kind in _SYMBOL_LINE.findall(listing):
        owner = name if kind == "class" else owner
        names.append(f"{owner}.{name}" if kind == "method" and owner else name)
    return list(dict.fromkeys(names))


def _users(listing: str) -> set[str] | None:
    """The files a `node --symbols-only` listing says depend on its file, or None when it names
    only some of them or none in a form this reads."""
    header = listing.partition("\n")[0]
    if header.endswith(_NO_USERS):
        return set()
    found = _USED_BY.search(header)
    if found is None:
        return None
    files = found.group(1).split(", ")
    return None if files[-1].startswith("+") else set(files)


def _dependents(worktree: Path, deadline: float, name: str) -> set[str]:
    """The files holding what uses the symbol `name` directly."""
    out = _codegraph(
        "impact", name, "--depth", "1", "--json", "-p", str(worktree), deadline=deadline
    )
    try:
        found = json.loads(out)
    except ValueError:
        # A name codegraph has not indexed is answered with a line of text and exit code 0.
        return set()
    try:
        return {str(item["filePath"]) for item in found["affected"]}
    except (KeyError, TypeError) as exc:
        raise CodegraphUnavailable(f"codegraph impact {name} printed no affected files") from exc


def _reaches(
    worktree: Path, declared: list[str], held: dict[str, str], deadline: float
) -> list[str]:
    lines: list[str] = []
    with ThreadPoolExecutor() as pool:
        for path in declared:
            # `impact` on a file path answers with that file alone, so the file's dependents
            # come from its `node` listing: a file none of whose dependents is held is skipped.
            listing = _codegraph(
                "node", "-f", path, "--symbols-only", "-p", str(worktree), deadline=deadline
            )
            users = _users(listing)
            if users is not None and not held.keys() & users:
                continue
            names = _symbols(listing)
            found = pool.map(partial(_dependents, worktree, deadline), names)
            for name, files in zip(names, found, strict=True):
                lines += [
                    f"{name} reaches {f} held by {held[f]}" for f in sorted(files & held.keys())
                ]
    return lines


def codegraph_lines(
    checkout: Path, worktree: Path, declared: list[str], held: dict[str, str], lock: Path
) -> list[str]:
    """What a claim prints after `codegraph: ` for a worktree of `checkout`: nothing when neither
    the CLI nor an index exists, and one `unavailable` line for any failure, never a raise.
    `declared` and `held` are repository-relative; `held` maps a file to the node holding it;
    `lock` serialises the first claim's `init` of `checkout` across processes."""
    if shutil.which("codegraph") is None and not codegraph_index(checkout).is_file():
        return []
    lines: list[str] = []
    try:
        deadline = time.monotonic() + CODEGRAPH_BUDGET
        _init_once(checkout, lock, deadline)
        _seed_index(checkout, worktree, deadline)
        lines.append(f"ready {worktree}")
        lines += _reaches(worktree, declared, held, deadline)
    except CodegraphUnavailable as exc:
        lines.append(f"unavailable ({exc})")
    return lines


def _nothing() -> None:
    return None


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _stop_process(job: Job) -> None:
    """Stops the detached process running `job`, with its git children, so a job expired under
    it cannot push or keep heartbeating a lease it no longer owns."""
    if job.pid is None or job.pid == os.getpid():
        return
    try:
        if job_process_alive(job.id, job.pid):
            os.killpg(job.pid, signal.SIGTERM)
    except OSError as exc:
        _log.warning("could not stop job %s (pid %s): %s", job.id, job.pid, exc)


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


@dataclass(frozen=True)
class ClaimResult:
    action: Action
    reason: str | None = None
    # What the harness runs, None when its profile leaves the tier to its own default.
    model: str | None = None
    # The model ref (a tier or a pinned id) `model` was resolved from.
    route: str | None = None
    model_note: str | None = None
    job: str | None = None
    repos: list[str] = field(default_factory=list)
    branch: str | None = None
    base: str | None = None
    # A task's worktree; for a container, the directory holding one worktree per repository.
    worktree: str | None = None
    # Repository name to the worktree the step works in there.
    worktrees: dict[str, str] = field(default_factory=dict)
    # The claim's own name, which closes its step; absent when nothing was claimed.
    token: str | None = None
    # Repository name to its `base`: the repositories of a container can land on different
    # default branches. `base` is the first repository's.
    bases: dict[str, str] = field(default_factory=dict)
    # Repository name to `repos.<repo>.remote`, None for a repository with no remote: a ref on
    # the spec's target is `<remote>/<base>` only where there is one.
    remotes: dict[str, str | None] = field(default_factory=dict)
    # `codegraph_lines` for each worktree the claim cut, or for a review the index of each commit
    # under review: advice only, the claim stands either way.
    codegraph: list[str] = field(default_factory=list)
    # Repository name to the commit the node's latest landing there squashed to: what a review
    # claimed from LANDED reads, since the target moves on under later landings. A repository
    # whose landing left no squash is absent.
    squashes: dict[str, str] = field(default_factory=dict)
    # Repository name to the cone its tree holds, or for a review the cone the reviewer cuts. A
    # full tree is absent and an empty list is the root files only.
    sparse: dict[str, list[str]] = field(default_factory=dict)


class Verified(NamedTuple):
    passed: bool
    report: str
    timed_out: bool = False


class LandingJobs(Protocol):
    def start_land(self, node_id: str) -> str: ...

    def start_sync(self, node_id: str, pairs: list[SyncPair]) -> str: ...


class _UnmovedBranches:
    """Branch facts for writes that change neither `merge` nor the parent, where the
    branch-base rule cannot fire."""

    def branch_exists(self, node_id: str) -> bool:
        return False

    def base_matches(self, node_id: str, new_target: str, new_top: str) -> bool:
        return True


class RedTarget(NamedTuple):
    repo: str
    target: str
    sha: str
    slug: str
    # When the oldest landing parked on it.
    since: datetime
    failing: list[str]
    # The parked landings no step is running on, so a new edge can reach them.
    held: list[str]
    existing: Node | None


class Claims:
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
        self.landing: LandingJobs | None = None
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
    ) -> Claims:
        container = create_container(root)
        db = container.get(DatabaseManager)
        ops = container.get(Operations)
        if actor is not None:
            ops = ops.with_actor(actor)
        cfg = config or ConfigStore(root).project()
        jobs = JobRepository(db)
        cache = CacheRepository(db)
        return cls(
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
        if lease.ttl_seconds is None:
            # Parked for an agent: never expires until someone takes it.
            return True
        age = (datetime.now(tz=UTC) - lease.last_heartbeat).total_seconds()
        return age <= lease.ttl_seconds

    def _locked_files(self, node: Node, action: Action | None, snap: Snapshot) -> list[str]:
        """The same union a claim locks and the display's `files_conflict` reads: one walk over
        the snapshot, through `SnapshotBuilder.lock_set`, so the two can never drift apart."""
        if action not in (Action.IMPLEMENT, Action.FIX):
            return []
        return self.snapshots.lock_set(node.id, snap)

    def blocked_reason(self, node: Node, snap: Snapshot, action: Action | None) -> str | None:
        """Why `node` cannot be claimed now, the first reason in claimability order; None when
        it can. `engine.selection` holds the graph rules, read only from `snap`'s one bulk read;
        a condition needs a command run, which only this live check can do, between the rules
        that must block ahead of it and the ones (starting with "no next action") that don't."""
        reason = selection.blocked_reason_before_condition(node, snap)
        if reason is not None:
            return reason
        reason = self._condition_reason(node, snap, action)
        if reason is not None:
            return reason
        return selection.blocked_reason_after_condition(
            node, snap, action, repo_order=self.config.repo_order
        )

    def _condition_reason(self, node: Node, snap: Snapshot, action: Action | None) -> str | None:
        data = snap.graph_data()
        stages = [
            ConditionStage.CLAIM,
            *([ConditionStage.LANDING] if action == Action.MERGE else []),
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

    def verify(self, node_id: str, ref: str, repo: str | None = None) -> Verified:
        """The node's verifications at `ref` (a container's: every descendant task's), limited to
        `repo` when given. An empty set passes and says so."""
        node = self.node(node_id)
        ids = (
            [d for d in self.ops.counted_descendants(node_id) if self.node(d).kind == NodeKind.TASK]
            if self.is_container(node)
            else [node_id]
        )
        repo_for: dict[str, str | None] = {i: self.node(i).target_repo for i in ids}
        checks = [
            v
            for i in ids
            if repo is None or repo_for[i] == repo
            for v in self.nodes.get_verifications(i)
        ]
        if not checks:
            return Verified(True, f"no verifications to run at {ref}: an empty set passes")
        results = self.ops.verification_engine.verify_all(
            checks,
            repo_for,
            ref,
            timeout=self.config.verify_timeout,
            jobs=self.config.verify_jobs,
            budget=self.config.verify_budget,
        )
        report = "\n".join(result_line(r) for r in results)
        return Verified(all(r.passed for r in results), report, any(r.timed_out for r in results))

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
            node = self.node(node_id)
            handed = self._hand_over(node, agent, session, ttl, harness)
            if handed is not None:
                return handed
            snap = self.snapshots.build()
            cycle = self.snapshots.cycle(node)
            action = lifecycle.next_action(cycle)
            reason = self.blocked_reason(node, snap, action) or selection.ungated_reason(
                selection.repos_of(snap, node.id, self.config.repo_order),
                selection.gated_repos(self.config),
            )
            if reason is not None or action is None:
                return ClaimResult(Action.BLOCKED, reason)
            # A FAILED node has no branch to sync, and a sync job there could never end.
            pairs = [] if action == Action.INVESTIGATE else self._sync_pairs(node.id, snap)
            units = self.sync_units(pairs) if pairs else []
            if units:
                # A dependency landed below a branch this node builds on: that branch catches up
                # before any step starts on it, never after.
                job = self._landing().start_sync(node.id, pairs)
                branches = ", ".join(dict.fromkeys(base for _, base, _ in units))
                return ClaimResult(Action.BLOCKED, f"syncing {branches}", job=job)
            return self._claim(
                node, cycle, action, agent, session, ttl, worktree_dir, snap, harness
            )
        finally:
            self.runtime.unreserve(node_id)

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
        action = Action.MERGE if job.kind == JobKind.LAND else Action.SYNC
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
        claimed = lifecycle.claim(cycle)
        after = apply_cycle(node, claimed)
        route = model_for(action, after, lifecycle.fix_round(claimed), self.config.models)
        model = resolve(route, harness, self.config)
        lease = Lease(
            task_id=node.id,
            agent_id=agent,
            session_id=session,
            branch_name=self._step_branch(after, action),
            ttl_seconds=ttl or self.ttl_for(action),
            action=cast(LeaseAction, action),
            review_hash=self._findings_hash(node.id) if action == Action.REVIEW else None,
            route=route,
        )
        locks = [
            FileLock(file_path=f, task_id=node.id) for f in self._locked_files(node, action, snap)
        ]
        if not self.runtime.claim(lease, locks, after):
            return ClaimResult(Action.BLOCKED, "claimed by another session at the same instant")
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
            },
        )
        try:
            begun = self._begin(after, action, worktree_dir, lease.token)
        except (OperationError, CalledProcessError, OSError, ValueError) as exc:
            self._unclaim(node, lease.token)
            detail = getattr(exc, "stderr", None) or str(exc)
            raise OperationError(f"claim of {node.id} undone: {detail}".strip(), 409) from exc
        held = self.runtime.get_lease(node.id)
        if held is None or held.token != lease.token:
            # The checkout outlived its claim: a release or a sweep took the step back, so the
            # node belongs to whoever holds it now and this late start hands out nothing.
            return ClaimResult(Action.BLOCKED, "the claim was released while its worktree was cut")
        if begun.worktree is not None:
            self.runtime.set_worktree(node.id, lease.token, begun.worktree)
        own = [lock.file_path for lock in locks]
        if action == Action.REVIEW:
            lines = self._review_index(begun)
        else:
            lines = self._codegraph(own, begun.worktrees, snap)
        return replace(
            begun,
            model=model,
            route=route,
            model_note=self._model_note(route, model, harness),
            token=lease.token,
            codegraph=lines,
        )

    @staticmethod
    def _model_note(route: str, model: str | None, harness: str) -> str | None:
        if model is not None:
            return None
        return f"harness default: harnesses.{harness}.models.{route} is unset"

    def _codegraph(self, own: list[str], worktrees: dict[str, str], snap: Snapshot) -> list[str]:
        # `start` swept expired leases before building `snap`, so every lock in it is live.
        locks = snap.graph_data().file_locks
        lines: list[str] = []
        for repo, worktree in worktrees.items():
            if not self.config.repo(repo).codegraph:
                continue
            prefix = f"{repo}:"
            # Another repository's key keeps its prefix, so it never equals a path codegraph
            # prints for this one.
            held = {lock.file_path.removeprefix(prefix): lock.task_id for lock in locks}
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

    def _step_branch(self, node: Node, action: Action) -> str:
        """The branch a step works on: the node's own, or for a review of landed code, the
        target it landed on in its first repository."""
        if action == Action.REVIEW and node.claimed_from == Status.LANDED:
            return self.target_ref(node.id, next(iter(self.repos_of(node.id)), None))
        return self.branch_of(node.id)

    @staticmethod
    def _past_landing(node: Node, action: Action) -> bool:
        """A container's review of its landed target, or the fix of what that review found: both
        work in every repository its code landed in, whether its own branch is there or not."""
        if action == Action.REVIEW:
            return node.claimed_from == Status.LANDED
        return action == Action.FIX and node.fix_for in (Outcome.REJECT, Outcome.APPROVE)

    def step_repos(self, node: Node, action: Action) -> list[str]:
        """The repositories a step works in: a container's own, narrowed before landing to those
        where its branch exists."""
        repos = self.repos_of(node.id)
        if self.is_container(node) and not self._past_landing(node, action):
            branch = self._step_branch(node, action)
            repos = [r for r in repos if gitops.rev_parse(self.root / r, f"refs/heads/{branch}")]
        return repos

    def step_worktrees(
        self, node: Node, action: Action, repos: list[str], worktree: str | None
    ) -> dict[str, str]:
        """The worktrees a claim's `worktree` names, as `_cut` laid them out: one per repository
        under it for a container, the path itself for a task."""
        if worktree is None or action not in (Action.IMPLEMENT, Action.FIX):
            return {}
        if self.is_container(node):
            return {repo: f"{worktree}/{repo}" for repo in repos}
        return {repos[0]: worktree} if repos else {}

    def sparse_dirs(self, node_id: str, repo: str) -> tuple[str, ...] | None:
        """The cone `repo`'s worktrees for `node_id` check out, `repos.<repo>.sparse` filled from
        the node and its parents, nearest first. None for a full checkout."""
        directories = self.config.repo(repo).sparse
        if directories is None:
            return None
        chain: list[tuple[str, Mapping[str, Any]]] = []
        current, seen = node_id, {node_id}
        while True:
            chain.append((current, self.node(current).frontmatter))
            parents = self.ops.node_repo.get_parent_ids(current)
            if not parents or parents[0] in seen:
                break
            current = parents[0]
            seen.add(current)
        try:
            return sparse.fill(directories, chain)
        except sparse.SparseValueError as exc:
            raise OperationError(str(exc), 409) from exc

    def _begin(
        self, node: Node, action: Action, worktree_dir: Path | None, token: str
    ) -> ClaimResult:
        if action == Action.INVESTIGATE:
            return ClaimResult(action, branch=self.branch_of(node.id), base=self.target_of(node.id))
        branch = self._step_branch(node, action)
        repos = self.step_repos(node, action)
        # Before any branch moves or tree is cut, so a refused value undoes the claim whole.
        cones = {repo: self.sparse_dirs(node.id, repo) for repo in repos}
        worktree: str | None = None
        worktrees: dict[str, str] = {}
        if action in (Action.IMPLEMENT, Action.FIX):
            worktree, worktrees = self._cut(
                node, repos, worktree_dir, token, fix=action == Action.FIX, cones=cones
            )
        job = self._landing().start_land(node.id) if action == Action.MERGE else None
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
            squashes=self.squashes_of(node, action, repos),
            sparse=self._sparse_map(action, worktrees, cones),
        )

    @staticmethod
    def cones_in(worktrees: Mapping[str, str]) -> dict[str, list[str]]:
        """The cone of each tree that is sparse; a full tree is absent."""
        cones = {repo: cone_of(Path(tree)) for repo, tree in worktrees.items()}
        return {repo: list(cone) for repo, cone in cones.items() if cone is not None}

    @classmethod
    def _sparse_map(
        cls,
        action: Action,
        worktrees: Mapping[str, str],
        cones: Mapping[str, tuple[str, ...] | None],
    ) -> dict[str, list[str]]:
        if action == Action.REVIEW:
            return {repo: list(cone) for repo, cone in cones.items() if cone is not None}
        if action in (Action.IMPLEMENT, Action.FIX):
            return cls.cones_in(worktrees)
        return {}

    def lease_sparse(
        self, node: Node, action: Action, repos: list[str], worktrees: Mapping[str, str]
    ) -> dict[str, list[str]]:
        """`ClaimResult.sparse` rebuilt for a lease read; a review whose fill is now refused
        leaves that repository out."""
        cones: dict[str, tuple[str, ...] | None] = {}
        if action == Action.REVIEW:
            for repo in repos:
                try:
                    cones[repo] = self.sparse_dirs(node.id, repo)
                except OperationError:
                    cones[repo] = None
        return self._sparse_map(action, worktrees, cones)

    def squashes_of(self, node: Node, action: Action, repos: list[str]) -> dict[str, str]:
        if action != Action.REVIEW or node.claimed_from != Status.LANDED:
            return {}
        recorded = self.recorded_squashes(node.id)
        return {repo: recorded[repo] for repo in repos if repo in recorded}

    def recorded_squashes(self, node_id: str) -> dict[str, str]:
        """The latest `squash: <repo> <sha>` line of the node's `:merge` section per repository:
        the commit its landing put on the target."""
        found = self.nodes.get_section(node_id, "merge")
        return squash_lines(found.content if found else "")

    def _landing(self) -> LandingJobs:
        if self.landing is None:
            raise OperationError("no landing engine is attached to these claims", 500)
        return self.landing

    def _cut(
        self,
        node: Node,
        repos: list[str],
        worktree_dir: Path | None,
        token: str,
        *,
        fix: bool,
        cones: Mapping[str, tuple[str, ...] | None],
    ) -> tuple[str, dict[str, str]]:
        """A worktree of the node's branch in each repository. A branch that already exists is
        checked out as it stands, never cut again: a fix continues its implement's commits, and a
        reopened or re-imported node resumes its branch. Write-time validation refuses a change
        of target once the branch exists, so an existing branch is cut from this node's target.
        A fix whose branch, in that repository, carries nothing its target lacks, as after a
        landing, builds on what landed: a task's branch is retired and the fix cut from the
        target, while a container's branch continues with the target merged in, so every tip it
        ever had stays in its history."""
        # An absolute worktree_dir replaces the root: `Path / absolute` is the absolute path.
        base_dir = self.root / (worktree_dir or self.config.worktree_dir)
        branch = self.branch_of(node.id)
        owner = CutOwner("lease", token)

        if not self.is_container(node):
            repo = repos[0]
            repo_dir, base = self.root / repo, self._base_ref(node.id, repo)
            at = base_dir / (node.id if repo == "." else f"{repo}-{node.id}")
            if fix and self._spent(repo_dir, branch, base):
                self._retire(repo, branch)
            self._note_aside(node.id, self._clear_cut_path(repo_dir, at, token))
            path = str(
                GitManager(repo_dir).create_worktree(
                    branch, at, base, owner=owner, sparse=cones[repo]
                )
            )
            return path, {repo: path}
        # Every base resolves before the first worktree, so a repository that refuses leaves none
        # behind in the repositories before it.
        bases = {repo: self._base_ref(node.id, repo) for repo in repos}
        # A container is never implemented: its only step with a worktree is a fix.
        squashes = self.recorded_squashes(node.id)
        worktrees: dict[str, str] = {}
        for repo in repos:
            repo_dir, at = self.root / repo, base_dir / node.id / repo
            if self._spent(repo_dir, branch, bases[repo], squashes.get(repo)):
                # Noted as each repository moves: a later repository's refusal must not leave a
                # moved branch or a set-aside worktree named nowhere.
                moved = self._continue(node.id, repo, branch, bases[repo])
                if moved:
                    self.note(node.id, "merge", "\n".join(moved))
            self._note_aside(node.id, self._clear_cut_path(repo_dir, at, token))
            worktrees[repo] = str(
                GitManager(repo_dir).create_worktree(
                    branch, at, bases[repo], owner=owner, sparse=cones[repo]
                )
            )
        return str(base_dir / node.id), worktrees

    def _continue(self, node_id: str, repo: str, branch: str, base: str) -> list[str]:
        """Moves `branch` in `repo` onto `base`'s head `H` while keeping its old tip in its
        history: a fast-forward when the tip is behind `H`, else a merge commit holding `H`'s
        tree on the old tip and `H`. The `:merge` lines of what moved, for the caller to write
        once its own write has committed; none when the branch is absent or holds `H`."""
        return self._continuation(node_id, repo, branch, base)[0]

    def _continuation(
        self, node_id: str, repo: str, branch: str, base: str
    ) -> tuple[list[str], Callable[[], None]]:
        """`_continue`'s lines, and a function that puts the branch and its worktree back where
        they were and raises nothing."""
        repo_dir = self.root / repo
        self._drop_dead_cuts(repo_dir, branch)
        old = gitops.rev_parse(repo_dir, f"refs/heads/{branch}")
        head = gitops.rev_parse(repo_dir, base)
        if not old or gitops.is_ancestor(repo_dir, head, old):
            return [], _nothing
        if gitops.is_ancestor(repo_dir, old, head):
            new, how = head, f"fast-forwarded to {head[:12]}"
        else:
            tree = gitops.tree_of(repo_dir, head)
            subject = f"merge({node_id}): continue {branch} on {base}"
            new = gitops.commit_merge(repo_dir, tree, old, head, subject)
            how = f"{base} merged in at {new[:12]}"
        lines = [f"{repo}: {branch} continues from {old[:12]}, {how}"]

        def refused(detail: str) -> OperationError:
            return OperationError(f"could not continue {branch} in {repo}: {detail}".strip(), 409)

        def move_back() -> None:
            moved = gitops.move_branch(repo_dir, branch, old, new)
            if moved.returncode != 0:
                _log.warning("could not restore %s in %s: %s", branch, repo, moved.stderr)

        worktree = GitManager(repo_dir).find_worktree(branch)
        if worktree is None:
            moved = gitops.move_branch(repo_dir, branch, new, old)
            if moved.returncode != 0:
                raise refused(moved.stderr)
            return lines, move_back
        if gitops.tracked_clean(worktree) and gitops.rev_parse(worktree, "HEAD") == old:
            moved = gitops.fast_forward(worktree, new)
            if moved.returncode != 0:
                raise refused(moved.stderr)

            def rewind() -> None:
                try:
                    gitops.rewind(worktree, old)
                except CalledProcessError as exc:
                    _log.warning("could not restore %s in %s: %s", branch, repo, exc.stderr)

            return lines, rewind
        n = 1
        while worktree.with_name(f"{worktree.name}@{n}").exists():
            n += 1
        aside = worktree.with_name(f"{worktree.name}@{n}")
        try:
            gitops.detach(worktree)
            gitops.move_worktree(repo_dir, worktree, aside)
        except CalledProcessError as exc:
            self._put_back(repo, branch, worktree, aside)
            raise refused(exc.stderr) from exc
        moved = gitops.move_branch(repo_dir, branch, new, old)
        if moved.returncode != 0:
            self._put_back(repo, branch, worktree, aside)
            raise refused(moved.stderr)

        def put_back() -> None:
            move_back()
            self._put_back(repo, branch, worktree, aside)

        kept = f"{repo}: {branch} worktree with uncommitted changes kept at {aside}"
        return [*lines, kept], put_back

    def _put_back(self, repo: str, branch: str, worktree: Path, aside: Path) -> None:
        """Returns a worktree `_continue` set aside to its path and its branch, raising nothing."""
        try:
            if aside.exists():
                gitops.move_worktree(self.root / repo, aside, worktree)
            gitops.attach(worktree, branch)
        except CalledProcessError as exc:
            _log.warning("could not restore %s's worktree in %s: %s", branch, repo, exc.stderr)

    def _note_aside(self, node_id: str, lines: list[str]) -> None:
        if lines:
            self.note(node_id, "merge", "\n".join(lines))

    def _clear_cut_path(self, repo_dir: Path, path: Path, token: str) -> list[str]:
        """Readies `path` for a cut. A tree registered there by a cut whose owner is gone, a kill
        mid-checkout included, is dropped; one locked by a live owner or by hand refuses the
        claim. A folder git does not list is set aside, never deleted: the `:merge` line names
        where it went. Its name keeps clear of the `<worktree>@<n>` a retired branch's worktree
        takes."""
        gitops.prune_worktrees(repo_dir)
        own = CutOwner("lease", token)
        entry = next(
            (e for e in gitops.worktree_entries(repo_dir) if e.path == path.resolve()), None
        )
        if entry is not None:
            if entry.locked is not None:
                gitops.drop_worktree(
                    repo_dir, path, keep_work=False, alive=self.ops.cut_alive, own=own
                )
                if any(e.path == path.resolve() for e in gitops.worktree_entries(repo_dir)):
                    raise OperationError(f"{path} is locked: {entry.locked}", 409)
            return []
        if not path.exists():
            return []
        n = 1
        while path.with_name(f"{path.name}@unregistered-{n}").exists():
            n += 1
        aside = path.with_name(f"{path.name}@unregistered-{n}")
        os.rename(path, aside)
        repo = os.path.relpath(repo_dir, self.root)
        return [f"{repo}: {path} held no git registration; set aside at {aside}"]

    def _drop_dead_cuts(self, repo_dir: Path, branch: str) -> None:
        """Drops every tree of `branch` locked by a tm cut whose owner is gone, so moving or
        retiring the branch's worktree never meets a half-checked-out tree."""
        for entry in gitops.worktree_entries(repo_dir):
            if entry.branch == branch and entry.locked is not None:
                gitops.drop_worktree(
                    repo_dir, entry.path, keep_work=False, alive=self.ops.cut_alive
                )

    @staticmethod
    def _spent(repo_dir: Path, branch: str, base: str, squash: str | None = None) -> bool:
        """A branch (False when absent) whose merge into `base` changes nothing, read from this repository's
        git and not from the node's record: a squashed container's branch is no ancestor of its
        target, yet merging it changes nothing, while a branch holding a commit `base` lacks (a
        fix the landing never reached in this repository) is kept, and so is one that conflicts.
        A target that edited a line again after `squash` took the branch makes that merge
        conflict, so a branch that does not carry its squash is read against the squash too."""
        if gitops.holds_nothing_past(repo_dir, base, branch):
            return True
        return (
            squash is not None
            and gitops.is_ancestor(repo_dir, squash, base)
            and not gitops.is_ancestor(repo_dir, squash, branch)
            and gitops.holds_nothing_past(repo_dir, squash, branch)
        )

    def _base_ref(self, node_id: str, repo: str) -> str:
        """The ref `node_id`'s branch is cut from in `repo`, creating each ancestor container
        branch on the way: a node builds on its landing target, never on the top branch past a
        parent that has not landed. A top branch not on its remote yet is cut from the repository's
        default branch, and the first landing on it creates it; with that one missing too, the
        claim is refused, since the landing would have nowhere to push."""
        repo_dir = self.root / repo
        parent = self.ops.landing_parent(self.node(node_id).id)
        if parent is None:
            top, remote = self.fetched_top(node_id, repo, fresh=True), self.ops.remote(repo)
            ref = gitops.tracking(remote, top)
            if not gitops.rev_parse(repo_dir, ref):
                lands = f"by pushing to {remote}" if remote else f"on {top}"
                raise OperationError(
                    f"{repo} has no {ref}: tm cuts branches from {ref} and lands {lands}", 409
                )
            return ref
        parent_branch = self.branch_of(parent)
        if not gitops.rev_parse(repo_dir, f"refs/heads/{parent_branch}"):
            gitops.ensure_branch(repo_dir, parent_branch, self._base_ref(parent, repo))
        return parent_branch

    def base_of(self, node_id: str, repo: str) -> str:
        """The branch `node_id`'s branch is read against in `repo`: the container branch it
        lands on, else its top as `fetched_top` reads it, which is the default branch the
        branch was cut from until the first landing creates the top."""
        parent = self.ops.landing_parent(node_id)
        return self.branch_of(parent) if parent else self.fetched_top(node_id, repo)

    def fetched_top(self, node_id: str, repo: str, *, fresh: bool = False) -> str:
        """The branch `node_id`'s chain lands on at the top in `repo`, fetched. One that does not
        exist yet reads as the repository's default branch, which the first landing on it
        creates."""
        repo_dir, remote = self.root / repo, self.ops.remote(repo)
        top, default = self.ops.landing_branch(node_id, repo), self.ops.default_branch(repo)
        self.seed_top(repo, top)
        self._fetch(repo, remote, top, fresh)
        if top != default and not gitops.rev_parse(repo_dir, gitops.tracking(remote, top)):
            self._fetch(repo, remote, default, fresh)
            return default
        return top

    def seed_top(self, repo: str, top: str) -> None:
        """With landings kept local, a top that is not a local branch yet is cut from what the
        fetch remote holds: the branch itself, else its default branch. An existing local top is
        the owner's to manage and is never touched."""
        remote = self.config.fetch_remote(repo)
        repo_dir = self.root / repo
        if self.ops.remote(repo) is not None or remote is None:
            return
        if gitops.rev_parse(repo_dir, f"refs/heads/{top}"):
            return
        # A failed fetch is not an error: the claim then refuses a repository with no base.
        gitops.fetch(repo_dir, remote, top)
        source = gitops.tracking(remote, top)
        if not gitops.rev_parse(repo_dir, source):
            default = self.ops.default_branch(repo)
            gitops.fetch(repo_dir, remote, default)
            source = gitops.tracking(remote, default)
        if gitops.rev_parse(repo_dir, source):
            gitops.ensure_branch(repo_dir, top, source)

    def _fetch(self, repo: str, remote: str | None, branch: str, fresh: bool) -> None:
        """A failed fetch leaves the tracking ref an earlier fetch wrote, which `fresh` refuses to
        read as current. A branch the remote answers that it lacks fails the fetch too: its
        tracking ref, if one is left, names a branch that is gone and is dropped."""
        if gitops.fetch(self.root / repo, remote, branch) or not fresh or remote is None:
            return
        repo_dir, ref = self.root / repo, gitops.tracking(remote, branch)
        if not gitops.rev_parse(repo_dir, ref):
            return
        sha, listed = gitops.ls_remote(repo_dir, remote, f"refs/heads/{branch}")
        if listed.returncode == 0 and not sha:
            gitops.drop_tracking(repo_dir, remote, branch)
            return
        raise OperationError(
            f"could not fetch {branch} from {remote} in {repo}: {ref} may be behind it", 409
        )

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
        """A named agent, or a claim's token, closes only its own live step: an agent whose lease
        expired and was claimed again must not close its successor's."""
        if agent is not None and (lease.agent_id != agent or not self.live(lease)):
            raise OperationError(
                f"{agent} holds no live lease on {node_id}; {lease.agent_id} does", 409
            )
        if token is not None and (lease.token != token or not self.live(lease)):
            raise OperationError(
                f"token {token} holds no live lease on {node_id}: another claim holds it now",
                409,
            )

    def complete(
        self,
        node_id: str,
        agent: str | None = None,
        token: str | None = None,
        superseded_by: list[str] | None = None,
    ) -> Status:
        node, lease = self._held(
            node_id, (Status.IMPLEMENTING, Status.FIXING, Status.INVESTIGATING), agent, token
        )
        if node.status == Status.INVESTIGATING:
            return self._end_investigation(node, lease, agent, token, superseded_by or [])
        if superseded_by:
            raise OperationError("--superseded-by closes an investigation only", 400)
        unanswered = [
            f.number for f in self.nodes.get_findings(node_id) if f.state == FindingState.OPEN
        ]
        if unanswered:
            raise OperationError(
                f"{node_id} has unanswered findings {_numbers(unanswered)}: answer each with "
                f"`tm finding close` or `tm finding dispute` first",
                409,
            )
        return self._advance(
            self._with_written_migrations(node),
            Event.COMPLETE,
            "task complete",
            holding=(lease, agent, token),
        )

    def _end_investigation(
        self,
        node: Node,
        lease: Lease,
        agent: str | None,
        token: str | None,
        superseded_by: list[str],
    ) -> Status:
        # The findings are the step it returns to; the investigation neither answers them nor
        # writes code, so no migration scan runs.
        with self.nodes.transaction():
            status = self._advance(
                node, Event.COMPLETE, "task complete", holding=(lease, agent, token)
            )
            # The lease is gone by now: `validation._busy` refuses a status change under one.
            for new_id in superseded_by:
                self.ops.supersede(node.id, new_id)
        return Status.SUPERSEDED if superseded_by else status

    def _step_diff_base(self, node: Node, repo: str) -> str:
        base = self.target_ref(node.id, repo)
        if not gitops.rev_parse(self.root / repo, base):
            base = self.ops.top_ref(repo, self.ops.default_branch(repo))
        return base

    def _with_written_migrations(self, node: Node) -> Node:
        """`node` declaring each file under its repository's `migrations` its branch changes: a
        step that writes a migration makes the node a migration writer from then on, so its fix
        is re-reviewed and it holds its repository's migration chain. Any other changed file the
        node does not declare, bar the repository's `unlocked_files`, refuses the close: no claim
        locked it, so another node may be writing it."""
        repo = node.target_repo
        if self.is_container(node) or repo is None:
            return node
        repo_dir = self.root / repo
        base = self._step_diff_base(node, repo)
        declared = declared_files_of(node, self.nodes.get_verifications(node.id))
        repo_config = self.config.repo(repo)
        written = []
        undeclared = []
        for f in gitops.changed_files(repo_dir, base, self.branch_of(node.id)):
            if f in declared:
                continue
            if writes_migration([f], repo_config.migrations):
                written.append(f)
            elif is_locked_path(f, repo_config.unlocked_files):
                undeclared.append(f)
        if undeclared:
            raise OperationError(
                f"{node.id}'s branch changes {', '.join(undeclared)}, which declared_files does "
                "not list: remove each from the branch, or declare it with "
                f"`tm task update {node.id} --set declared_files=[...]`",
                409,
            )
        if not written:
            return node
        frontmatter = {**node.frontmatter, "declared_files": [*declared, *written]}
        return node.model_copy(update={"frontmatter": frontmatter})

    def review(
        self,
        node_id: str,
        approve: bool,
        clean: bool = False,
        agent: str | None = None,
        token: str | None = None,
    ) -> Status:
        node, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        findings = self.nodes.get_findings(node_id)
        recorded = _hash_of(findings) != lease.review_hash
        if clean and recorded:
            raise OperationError(
                f"--clean says nothing was found, but {node_id}'s findings changed since the "
                "claim: drop --clean",
                409,
            )
        if not clean and not recorded:
            raise OperationError(
                f"no finding on {node_id} was recorded or reopened since the claim: record each "
                "with `tm finding add`, or pass --clean when nothing is found",
                409,
            )
        open_ = [f for f in findings if f.state == FindingState.OPEN]
        blocking = [f.number for f in open_ if f.severity == Severity.BLOCKING]
        if approve and blocking:
            raise OperationError(
                f"{node_id} has open blocking findings {_numbers(blocking)}: reject it, since "
                "a blocking finding holds the landing",
                409,
            )
        if not approve and not blocking:
            raise OperationError(
                f"{node_id} has no open blocking finding: approve it, since minor findings are "
                "fixed after it lands",
                409,
            )
        event = Event.APPROVE if approve else Event.REJECT
        return self._advance(
            node,
            event,
            "task review",
            verdict=_verdict(open_),
            evidence="\n".join(_line(f) for f in open_),
            holding=(lease, agent, token),
        )

    def add_finding(
        self,
        node_id: str,
        severity: Severity,
        at: str,
        breaks: str,
        rule: str | None = None,
        agent: str | None = None,
        token: str | None = None,
    ) -> Finding:
        if not at.strip() or not breaks.strip():
            raise OperationError("a finding names where it is (--at) and what breaks (--breaks)")
        _, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            same = _same_claim(at, breaks)
            for f in self.nodes.get_findings(node_id):
                if _same_claim(f.at, f.breaks) == same:
                    raise OperationError(
                        f"{node_id} already holds this finding as #{f.number} ({f.state.value}): "
                        + (
                            "it stands as filed"
                            if f.state == FindingState.OPEN
                            else f"`tm finding reopen {node_id} {f.number}` when it still holds"
                        ),
                        409,
                    )
            found = self.nodes.add_finding(
                Finding(node_id=node_id, severity=severity, at=at, breaks=breaks, rule=rule)
            )
        self._ledger("finding add", node_id, {"number": found.number, "severity": severity.value})
        return found

    def add_check(
        self,
        node_id: str,
        deleted: str,
        test: str | None,
        agent: str | None = None,
        token: str | None = None,
        waived: str | None = None,
    ) -> Check:
        """Records one red-check deletion of the implement or fix step holding `node_id`: `test`
        is the test that failed with it, or None when every test still passed. `waived` instead
        records why a line read as a guard is none."""
        result = CheckResult.GREEN if test is None else CheckResult.RED
        if waived is not None:
            result, test = CheckResult.WAIVED, waived
        try:
            check = Check(
                node_id=node_id,
                deleted=deleted.strip(),
                result=result,
                test=test,
            )
        except ValidationError:
            raise OperationError(
                "a check names what was deleted (--deleted <file>:<line>) and either the test "
                "that failed (--red <test>), --green, or why it is no guard (--waive <why>)"
            ) from None
        _, lease = self._held(node_id, (Status.IMPLEMENTING, Status.FIXING), agent, token)
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            added = self.nodes.add_check(check)
        self._ledger("check add", node_id, {"number": added.number, "result": added.result.value})
        return added

    def add_note(
        self, node_id: str, text: str, agent: str | None = None, token: str | None = None
    ) -> Note:
        if not text.strip() or "\n" in text.strip():
            raise OperationError("a note is one line of text")
        held, lease = self._held(
            node_id, (Status.IMPLEMENTING, Status.FIXING, Status.INVESTIGATING), agent, token
        )
        text = text.strip()
        if held.status == Status.INVESTIGATING:
            text = _INVESTIGATION_NOTE + text
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            added = self.nodes.add_note(Note(node_id=node_id, text=text))
        self._ledger("note add", node_id, {"number": added.number})
        return added

    def answer_finding(
        self,
        node_id: str,
        number: int,
        state: FindingState,
        answer: str,
        agent: str | None = None,
        token: str | None = None,
    ) -> None:
        """Closes finding `number` with the commit that fixed it, or disputes it with the evidence
        that refutes it: the implement or fix step holding `node_id` answers its findings."""
        _, lease = self._held(node_id, (Status.IMPLEMENTING, Status.FIXING), agent, token)
        if state == FindingState.CLOSED:
            answer = self._closing_commit(node_id, answer)
        elif not answer.strip():
            raise OperationError("a dispute carries the evidence that refutes the finding")
        self._set_finding(node_id, number, state, answer, lease, agent, token)

    def reopen_finding(
        self, node_id: str, number: int, agent: str | None = None, token: str | None = None
    ) -> None:
        """A review that finds an answered finding still holds opens it again."""
        _, lease = self._held(node_id, (Status.REVIEWING,), agent, token)
        self._set_finding(node_id, number, FindingState.OPEN, None, lease, agent, token)

    def _set_finding(
        self,
        node_id: str,
        number: int,
        state: FindingState,
        answer: str | None,
        lease: Lease,
        agent: str | None,
        token: str | None,
    ) -> None:
        with self.nodes.transaction():
            self._still_held(node_id, lease, agent, token)
            if not self.nodes.answer_finding(node_id, number, state, answer):
                raise OperationError(f"{node_id} has no finding {number}", 404)
        self._ledger("finding " + state.value, node_id, {"number": number, "answer": answer})

    def _closing_commit(self, node_id: str, ref: str) -> str:
        """The commit `ref` names, when it is on `node_id`'s branch and not yet on its target: a
        commit the target already holds predates the finding, so it cannot have fixed it."""
        branch = self.branch_of(node_id)
        for repo in self.repos_of(node_id):
            repo_dir = self.root / repo
            sha = gitops.rev_parse(repo_dir, ref)
            target = self.target_ref(node_id, repo)
            if (
                sha
                and gitops.is_ancestor(repo_dir, sha, branch)
                and not gitops.is_ancestor(repo_dir, sha, target)
            ):
                return sha
        raise OperationError(
            f"{ref!r} names no commit on {branch} that its target lacks: close with the fixing "
            "commit"
        )

    def release(
        self,
        node_id: str,
        blocked: Blocker | None = None,
        agent: str | None = None,
        token: str | None = None,
    ) -> Status:
        node = self.node(node_id)
        lease = self.runtime.get_lease(node_id)
        if lease is None:
            raise OperationError(f"{node_id} holds no lease to release", 409)
        self.own(node_id, lease, agent, token)
        if blocked is not None:
            if not (blocked.depends or blocked.decision or blocked.condition):
                raise OperationError(
                    "--blocked names what the node now waits on: --depends, --decision or "
                    "--condition",
                    400,
                )
            if blocked.condition is not None and not is_executable(blocked.condition.command):
                raise OperationError(
                    "a condition needs a command that exits 0 once it holds; a question for a "
                    "person is a --decision",
                    400,
                )
            self._check_edges(node_id, blocked.depends)
        has_job = any(j.state in LIVE_JOBS for j in self.jobs.for_node(node_id))
        if Status(node.status) not in IN_STEP and not has_job:
            raise OperationError(f"{node_id} is {node.status}, not mid-step", 409)
        event = Event.RELEASE_BLOCKED if blocked is not None else Event.RELEASE
        with self.nodes.transaction():
            # The job rows roll back with a refused release; the process stops only on commit.
            self._expire_jobs(node_id)
            return self._advance(node, event, "task release", blocker=blocked)

    def heartbeat(self, node_id: str) -> bool:
        return self.runtime.heartbeat(node_id)

    def sweep(self) -> list[str]:
        swept = self.runtime.sweep_expired_leases()
        self.runtime.sweep_expired_reservations()
        # A job whose process died any way at all (OOM kill, session teardown) never ends its
        # own row, so its node would wait out the lease ttl.
        for job in self.jobs.list_jobs(states={JobState.RUNNING}):
            if job.pid is not None and _pid_gone(job.pid) and job.node_id not in swept:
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
        return swept

    def landed(self, node_id: str, report: str, commit: str) -> Status:
        # The gate a failed landing stopped on has now passed on `commit`, which answers its
        # finding; left open, nothing could close it once the node is past its fix step.
        with self.nodes.transaction():
            closed = [
                f.number
                for f in self.nodes.get_findings(node_id)
                if f.source == FindingSource.LANDING and f.state == FindingState.OPEN
            ]
            for number in closed:
                self.nodes.answer_finding(node_id, number, FindingState.CLOSED, commit)
            status = self._advance(
                self.node(node_id), Event.LANDED, "job land", note=("merge", report)
            )
        for number in closed:
            self._ledger("finding closed", node_id, {"number": number, "answer": commit})
        return status

    def landing_failed(self, node_id: str, finding: str) -> Status:
        # Recorded as a blocking finding, so its fix answers it like any other.
        landing = Finding(
            node_id=node_id,
            source=FindingSource.LANDING,
            severity=Severity.BLOCKING,
            at="landing",
            breaks=finding,
        )
        with self.nodes.transaction():
            self.nodes.add_finding(landing)
            return self._advance(
                self.node(node_id),
                Event.OWN_DEFECT,
                "job land",
                note=("merge", finding),
                evidence=finding,
            )

    def landing_blocked(self, node_id: str, why: str) -> Status:
        """The node goes back to where its merge was claimed from; a condition is not a failure."""
        return self._advance(
            self.node(node_id), Event.RELEASE_BLOCKED, "job land", note=("merge", why)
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
                    held=[n for n, _, _ in entries if not self.ops.busy(n)],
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
            if t.existing is None and t.held and at - t.since >= self._red_target_decision_after()
        ]

    def red_target_deadlines(self) -> list[datetime]:
        """When each red target still without a decision falls due."""
        return [
            t.since + self._red_target_decision_after()
            for t in self._red_targets()
            if t.existing is None and t.held
        ]

    def _escalate_red_targets(self) -> list[str]:
        """One decision per red target that has held landings longer than
        red_target_decision_after, blocking every landing it holds. A node mid-step cannot take
        a new edge and is linked on a later sweep; a refusal is logged, never raised, since
        every claim sweeps first."""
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
        live = [j for j in self.jobs.for_node(node_id) if j.state in LIVE_JOBS]
        for job in live:
            if self.jobs.set_state(job.model_copy(update={"state": JobState.EXPIRED}), LIVE_JOBS):
                # Inside a transaction the process outlives a rollback of its job's row.
                self.nodes.db.after_commit(partial(_stop_process, job))
            self.jobs.release_branch(job.repo, job.target, job.id)
        return len(live)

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
            # Every event that moves a node ends the step its lease was for.
            self.runtime.release_lease(node.id)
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
                if node.status == Status.INVESTIGATING:
                    reason = _UNFINISHED_INVESTIGATION
                else:
                    reason = _FAILED_BECAUSE.get(event, "its step failed")
                open_failed_decision(
                    self.ops, node.id, reason, self._with_investigation(node.id, evidence)
                )
            roll_up_ancestors(self.ops, node.id)
        self._ledger(
            command, node.id, {"event": event.value, "from": node.status, "to": nxt.status}
        )
        return nxt.status

    def _with_investigation(self, node_id: str, evidence: str) -> str:
        found = [
            f"{n.text.removeprefix(_INVESTIGATION_NOTE)}"
            for n in self.nodes.get_notes(node_id)
            if n.text.startswith(_INVESTIGATION_NOTE)
        ]
        if not found:
            return evidence
        return "\n\n".join([evidence, "Already investigated:", *found]).strip()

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

    def _idle(self, node_id: str) -> None:
        lease = self.runtime.get_lease(node_id)
        if lease is not None and self.live(lease):
            raise OperationError(
                f"{node_id} is mid-step, held by {lease.agent_id}: wait for the step to end, "
                "or release it",
                409,
            )
        job = next((j for j in self.jobs.for_node(node_id) if j.state in LIVE_JOBS), None)
        if job is not None:
            raise OperationError(f"{node_id} has job {job.id} {job.state}: wait for it", 409)

    def reopen(self, node_id: str, note: str, new_branch: bool = False) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        open_decisions = [
            d
            for d in self.nodes.get_dependencies(node_id)
            if (dep := self.nodes.get_node(d)) is not None
            and stored_status(dep) == DecisionStatus.OPEN
        ]
        if open_decisions:
            raise OperationError(
                f"an open decision blocks {node_id} ({', '.join(open_decisions)}): answer it first",
                409,
            )
        counted = [s for s in self._child_statuses(node_id) if s not in EXITS]
        all_done = bool(counted) and all(s == Status.COMPLETED for s in counted)
        try:
            nxt = lifecycle.reopen(self.snapshots.cycle(node), all_done, new_branch)
        except LifecycleError as exc:
            raise OperationError(str(exc), 409) from exc
        retired: list[str] = []
        lines: list[str] = []
        undo: Callable[[], None] = _nothing
        if new_branch:
            retired, undo = self._retire_branch(node_id)
        elif stored_status(node) == Status.COMPLETED:
            # A completed container's branch is on its target already; its new children are cut
            # from it with the target's head merged in.
            lines, undo = self._continue_branch(node_id)
        try:
            status = self._rewrite(node, nxt, ("reopen", note), "task reopen", clear_verdict=True)
        except BaseException:
            # A refused write leaves the node as it was, so its branches and worktrees stay too.
            undo()
            raise
        if self.is_container(node):
            self._note_retired(node_id, *retired)
        if lines:
            self.note(node_id, "merge", "\n".join(lines))
        return status

    def reset(self, node_id: str, to: Status, note: str, outcome: Outcome | None = None) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        if to in (Status.LANDED, Status.COMPLETED):
            self._prove_landed(node_id)
        # A reset says where the node is, and only LANDED or COMPLETED, proven above, says its
        # code is on its target: a reset to REVIEWED or FIXED leaves it off.
        unlanded = node.model_copy(update={"on_target": False})
        try:
            nxt = lifecycle.reset(self.snapshots.cycle(unlanded), to, outcome)
        except LifecycleError as exc:
            raise OperationError(str(exc), 400) from exc
        return self._rewrite(unlanded, nxt, ("reset", note), "task reset")

    def defer(self, node_id: str, note: str) -> Status:
        return self._set_aside(node_id, note, lifecycle.defer, "deferral", "task defer")

    def abandon(self, node_id: str, note: str) -> Status:
        return self._set_aside(node_id, note, lifecycle.abandon, "abandonment", "task abandon")

    def _set_aside(
        self,
        node_id: str,
        note: str,
        rule: Callable[[Cycle], Cycle],
        key: str,
        command: str,
    ) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        try:
            nxt = rule(self.snapshots.cycle(node))
        except LifecycleError as exc:
            raise OperationError(str(exc), 409) from exc
        return self._rewrite(node, nxt, (key, note), command)

    def _rewrite(
        self,
        node: Node,
        nxt: Cycle,
        note: tuple[str, str],
        command: str,
        *,
        clear_verdict: bool = False,
    ) -> Status:
        after = apply_cycle(node, nxt)
        if clear_verdict:
            after = after.model_copy(update={"verdict": None})
        with self.nodes.transaction():
            # Read inside the transaction, so a claim landing just before it is seen.
            before = self.snapshots.build()
            self.nodes.save_node(after)
            self._refuse(validate(before, self.snapshots.build(), {node.id}, _UnmovedBranches()))
            clear_red_targets(self.nodes, node.id)
            self.note(node.id, *note)
            if nxt.status in (Status.DEFERRED, Status.ABANDONED):
                self._strand(node.id, nxt.status)
            roll_up_ancestors(self.ops, node.id)
        self._ledger(command, node.id, {"from": node.status, "to": nxt.status})
        return nxt.status

    def _prove_landed(self, node_id: str) -> None:
        """Each repository is proven by the commit a squashed landing recorded there, else by
        the node's branch being on its target; either way its checks run on that target."""
        branch = self.branch_of(node_id)
        at_top = self.ops.landing_parent(node_id) is None
        node = self.node(node_id)
        container = self.is_container(node)
        squashes = self.recorded_squashes(node_id) if container and node.on_target else {}
        repos = self.repos_of(node_id)
        if not container and not repos:
            raise OperationError(
                f"{node_id} has no target_repo: nothing proves it landed; set --repo first", 409
            )
        for repo in repos:
            repo_dir = self.root / repo
            target, ref = self.target_of(node_id, repo), self.target_ref(node_id, repo)
            if at_top:
                self._fetch(repo, self.ops.remote(repo), target, fresh=True)
            held = gitops.rev_parse(repo_dir, f"refs/heads/{branch}")
            squash = squashes.get(repo)
            if squash is not None and not gitops.is_ancestor(repo_dir, squash, ref):
                raise OperationError(f"{squash[:12]} is not on {target} in {repo}: land it", 409)
            if squash is not None and not gitops.is_ancestor(repo_dir, squash, branch):
                # A squash the branch does not carry: what the branch holds past it is read as
                # what merging the branch into the squash would change.
                if held and not gitops.holds_nothing_past(repo_dir, squash, branch):
                    raise OperationError(
                        f"{branch} holds commits that {squash[:12]} did not take in {repo}: "
                        "land it",
                        409,
                    )
            elif held:
                # A continued branch carries its squash and the target's later commits, so it is
                # on its target when merging it there changes nothing.
                on = gitops.is_ancestor(repo_dir, branch, ref) or (
                    container and gitops.holds_nothing_past(repo_dir, ref, branch)
                )
                if not on:
                    raise OperationError(
                        f"{branch} is not on {target} in {repo}: land it first", 409
                    )
            elif not container:
                raise OperationError(f"{branch} does not exist in {repo}", 409)
            # Each repository's checks read the target that repository's code landed on.
            passed, report, _ = self.verify(node_id, ref, repo)
            if not passed:
                raise OperationError(f"verifications red on {target} in {repo}:\n{report}", 409)

    def _retire_branch(self, node_id: str) -> tuple[list[str], Callable[[], None]]:
        """Keeps the old branch as `<branch>@<n>`, and its worktree beside the old path under the
        same suffix, so the reopened node is cut clean where its worktree always goes. Every
        cloned repository is swept: a set-aside child that later comes back would otherwise build
        on the old branch in a repository only it touched. The names it moved to, and a function
        that puts every repository back as it was."""
        branch = self.branch_of(node_id)
        undos: list[Callable[[], None]] = []

        def undo_all() -> None:
            for undo in undos:
                undo()

        retired: list[str] = []
        try:
            for repo in self.known_repos():
                name, undo = self._retire(repo, branch)
                undos.append(undo)
                if name:
                    retired.append(name)
        except BaseException:
            undo_all()
            raise
        return retired, undo_all

    def _continue_branch(self, node_id: str) -> tuple[list[str], Callable[[], None]]:
        """Continues a completed container's branch in every cloned repository that holds it, its
        base's head merged in; a branch holding commits its base lacks, such as a landed child's
        that was later deferred, is set aside instead, since merging the base cannot make it
        landed. The `:merge` lines of both, and a function that puts every repository back as it
        was and raises nothing."""
        branch = self.branch_of(node_id)
        squashes = self.recorded_squashes(node_id)
        lines: list[str] = []
        undos: list[Callable[[], None]] = []

        def undo_all() -> None:
            for undo in undos:
                undo()

        try:
            for repo in self.known_repos():
                repo_dir = self.root / repo
                # Resolving the base fetches or creates branches, so a repository without the
                # branch is left untouched.
                if not gitops.rev_parse(repo_dir, f"refs/heads/{branch}"):
                    continue
                base = self._base_ref(node_id, repo)
                if self._spent(repo_dir, branch, base, squashes.get(repo)):
                    moved, undo = self._continuation(node_id, repo, branch, base)
                    lines += moved
                else:
                    name, undo = self._retire(repo, branch)
                    lines.append(f"{repo}: {branch} held commits {base} lacks, set aside as {name}")
                undos.append(undo)
        except BaseException:
            undo_all()
            raise
        return lines, undo_all

    def _note_retired(self, node_id: str, *names: str) -> None:
        """Records where a container's granular history went when `tm task reopen --new-branch`
        sets its branch aside, the only writer of a `retired:` line: the first one is the
        `backup` of its first landing, since a fix continues the container's own branch."""
        found = self.nodes.get_section(node_id, "merge")
        text = found.content if found else ""
        if names and not re.search(r"^retired: ", text, re.MULTILINE):
            self.note(node_id, "merge", f"granular history kept\nretired: {names[0]}")

    def _retire(self, repo: str, branch: str) -> tuple[str, Callable[[], None]]:
        """Retires `branch` in `repo`: the name it moved to, and a function that moves it back and
        raises nothing."""
        repo_dir = self.root / repo
        if not gitops.rev_parse(repo_dir, f"refs/heads/{branch}"):
            return "", _nothing
        self._drop_dead_cuts(repo_dir, branch)
        n = 1
        while gitops.rev_parse(repo_dir, f"refs/heads/{branch}@{n}"):
            n += 1
        worktree = GitManager(repo_dir).find_worktree(branch)
        retired = worktree.with_name(f"{worktree.name}@{n}") if worktree is not None else None

        def undo() -> None:
            try:
                if gitops.rev_parse(repo_dir, f"refs/heads/{branch}@{n}"):
                    gitops.rename_branch(repo_dir, f"{branch}@{n}", branch)
                if worktree is not None and retired is not None and retired.exists():
                    gitops.move_worktree(repo_dir, retired, worktree)
            except CalledProcessError as exc:
                _log.warning("could not restore %s in %s: %s", branch, repo, exc.stderr or exc)

        try:
            if worktree is not None and retired is not None:
                gitops.move_worktree(repo_dir, worktree, retired)
            gitops.rename_branch(repo_dir, branch, f"{branch}@{n}")
        except CalledProcessError as exc:
            undo()
            raise OperationError(
                f"could not retire {branch} in {repo}: {exc.stderr or exc}".strip(), 409
            ) from exc
        return f"{branch}@{n}", undo

    def _strand(self, node_id: str, status: Status) -> None:
        dependents = stranded_dependents(self.ops, node_id)
        if dependents:
            open_stranded_decision(self.ops, node_id, status, dependents)

    def _child_statuses(self, node_id: str) -> list[Status]:
        return [
            Status(kid.status)
            for kid_id in self.nodes.get_children(node_id)
            if (kid := self.nodes.get_node(kid_id)) is not None and kid.kind != NodeKind.DECISION
        ]

    def known_repos(self) -> list[str]:
        """Every repository the estate names that is cloned under the root."""
        names = [
            *self.config.repo_order,
            *self.config.repos,
            *(n.target_repo for n in self.nodes.list_nodes() if n.target_repo),
        ]
        return [r for r in dict.fromkeys(names) if (self.root / r / ".git").exists()]

    def _sync_pairs(self, node_id: str, snap: Snapshot) -> list[SyncPair]:
        """(source, base, carrier) per merge a claim of `node_id` may need: the carrier is the
        node whose landing put the dependency's code on the source."""
        pairs: list[SyncPair] = []
        for dep in snap.inherited_edges(node_id):
            if not isinstance(snap.status(dep), Status):
                continue
            carrier = meeting(snap, node_id, dep)
            for source, base in sync_pairs(snap, node_id, dep):
                if (source, base, carrier) not in pairs:
                    pairs.append((source, base, carrier))
        return pairs

    def sync_units(self, pairs: list[SyncPair]) -> list[tuple[str, str, str]]:
        """(source ref, base branch, repository) for each pair and repository where the base
        lacks both the carrier's landed branch and the source. Only the dependency's code
        triggers a sync, never the source merely moving on; a repository without the carrier's
        branch has nothing to sync. A carrier landed with an empty diff is on the source's tree
        but not its history, so the base holding the source is what ends its sync."""
        units: list[tuple[str, str, str]] = []
        fetched: set[tuple[str, str]] = set()
        for source, base, carrier in pairs:
            base_branch, carried = self.branch_of(base), self.branch_of(carrier)
            for repo in self.known_repos():
                repo_dir = self.root / repo
                # `base` lands on `source`, so the source is read where `base`'s landing reads it.
                source_ref = self.target_ref(base, repo)
                top = self.target_of(base, repo) if source.startswith(TOP) else None
                if top is not None and (repo, top) not in fetched:
                    gitops.fetch(repo_dir, self.ops.remote(repo), top)
                    fetched.add((repo, top))
                present = all(
                    gitops.rev_parse(repo_dir, ref)
                    for ref in (f"refs/heads/{base_branch}", f"refs/heads/{carried}", source_ref)
                )
                unit = (source_ref, base_branch, repo)
                if (
                    present
                    and not gitops.is_ancestor(repo_dir, carried, base_branch)
                    and not gitops.is_ancestor(repo_dir, source_ref, base_branch)
                    and unit not in units
                ):
                    units.append(unit)
        return units

    def hold_for_sync(self, node_id: str) -> bool:
        """tm's own lease on the node while its sync runs: the node stays at its status and
        unclaimed, and the sync's agent, if one is needed, takes this lease over.

        The claim expects the node's own status, so a racing claim that moved the node, or
        already holds it, makes this one write nothing."""
        node = self.node(node_id)
        lease = Lease(
            task_id=node_id,
            agent_id="tm",
            session_id="tm",
            branch_name=self.branch_of(node_id),
            ttl_seconds=self.ttl_for(Action.SYNC),
            action=Action.SYNC,
        )
        return self.runtime.claim(lease, [], node, expected=Status(node.status))

    def sync_done(self, node_id: str) -> None:
        self.node(node_id)
        self.runtime.release_lease(node_id)
        self._ledger("job sync", node_id, {"state": JobState.SUCCEEDED.value})

    def _findings_hash(self, node_id: str) -> str:
        return _hash_of(self.nodes.get_findings(node_id))

    def note(self, node_id: str, key: str, text: str) -> None:
        """Appends a timestamped entry to `node_id:key`, keeping what earlier entries said."""
        found = self.nodes.get_section(node_id, key)
        existing = found.content if found else ""
        entry = f"{datetime.now(tz=UTC):%Y-%m-%d %H:%M} {text}"
        # set_section rewrites the header unless it is passed, and a note must keep the user's.
        self.ops.set_section(
            node_id,
            key,
            f"{existing}\n\n{entry}" if existing else entry,
            found.header if found else None,
        )

    def _ledger(self, command: str, node_id: str, payload: dict[str, Any]) -> None:
        self.ops.ledger_repo.append(
            LedgerEvent(
                actor_id=self.ops.actor, command=command, target_id=node_id, payload=payload
            )
        )


def squash_lines(merge: str) -> dict[str, str]:
    return dict(re.findall(r"^squash: (\S+) ([0-9a-f]{7,64})$", merge, re.MULTILINE))


def _hash_of(findings: list[Finding]) -> str:
    rows = [f.model_dump(mode="json") for f in findings]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def _numbers(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def _same_claim(at: str, breaks: str) -> tuple[str, str]:
    """A finding's identity: where it is and what breaks, read past case and spacing."""
    return " ".join(at.split()).casefold(), " ".join(breaks.split()).casefold()


def _line(f: Finding) -> str:
    return f"#{f.number} {f.severity.value} {f.at}: {f.breaks}"


def _verdict(open_: list[Finding]) -> str:
    """The line shown beside the status, counted from the findings left open."""
    counts = [
        f"{n} {severity.value}"
        for severity in Severity
        if (n := sum(f.severity == severity for f in open_))
    ]
    return ", ".join(counts) + " open" if counts else "nothing open"
