"""Starting merge and sync jobs, the step table, launching a runner and the job record."""

import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self

from taskmanager.core.models import Job, JobPhase, PhasePart
from taskmanager.core.status import Action, JobKind, JobState, Outcome, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import PatienceEnded, patient
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.utils import lease_alive
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import LIVE_JOBS, Claims, SyncUnit
from taskmanager.engine.claims.verify import Verified
from taskmanager.engine.config import Gate, ProjectConfig
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.operations import OperationError

HEARTBEAT_SECONDS = 30
LOCK_WAIT_SECONDS = 120
# A merge job's steps: the merge tree, the checks on it, and the move of the target.
MERGE_REF = "merge-ref"
CHECKS = "checks"
MERGE = "merge"
# What a step that built nothing new hands the merge step: the target already holds the branch.
PUSHED = "pushed"
LIVE = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})
# The states a landing ends in for good; `needs_agent` is a stop, and a resume carries on from it.
TERMINAL = frozenset({JobState.SUCCEEDED, JobState.OWN_DEFECT, JobState.CONDITION_UNMET})
_logger = logging.getLogger(__name__)
_RUN_HEADER = re.compile(
    r"^=== (?:gate (tip|base|rerun)|(verify)) (\S+).* (?:red|green) ===$", re.MULTILINE
)


class Jobs:
    if TYPE_CHECKING:

        def _needs_agent(self, job: Job, reason: str, **detail: str) -> JobState: ...
        def _build(self, job: Job) -> str | JobState: ...
        def _gate(self, job: Job) -> str | JobState: ...
        def _push(self, job: Job) -> str | JobState: ...
        def _verify(self, job: Job) -> JobState: ...
        def _sync(self, job: Job) -> JobState: ...
        def _keep_verify(self, job: Job, sha: str, verified: Verified) -> None: ...

    def _release_branch(self, repo: str, branch: str, holder: str) -> None:
        """Runs in a `finally`, so a failed delete must not replace the landing's own outcome; a
        branch lock left behind is reclaimed from its dead holder."""
        try:
            self.jobs.release_branch(repo, branch, holder)
        except sqlite3.Error as exc:
            print(
                f"could not release the lock on {repo} {branch} held by {holder}: {exc}",
                file=sys.stderr,
            )

    def __init__(
        self,
        root: Path,
        config: ProjectConfig,
        claims: Claims,
        cache: CacheRepository,
        jobs: JobRepository,
        detach: bool = True,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self.config = config
        self.claims = claims
        self.cache = cache
        self.jobs = jobs
        self.detach = detach
        self.sleep = sleep
        self.clock = clock
        self.monotonic = monotonic
        claims.landing = self

    @classmethod
    def open(cls, root: Path, actor: str | None = None) -> Self:
        claims = Claims.open(root, actor=actor)
        return cls(root, claims.config, claims, CacheRepository(claims.nodes.db), claims.jobs)

    def start_merge(self, node_id: str) -> str:
        """Only a merge claim lands a node: anything else would push code no review passed, with
        no lease holding the node while it lands."""
        node = self.claims.node(node_id)
        lease = self.claims.runtime.get_lease(node_id)
        if (
            node.status != Status.MERGING
            or lease is None
            or lease.action != Action.MERGE
            or not self.claims.live(lease)
        ):
            raise OperationError(
                f"{node_id} is {node.status} with no live merge lease: only a merge claim "
                f"lands it, through `tm task start {node_id}`",
                409,
            )
        if any(
            j.kind == JobKind.MERGE and j.state in LIVE_JOBS for j in self.jobs.for_node(node_id)
        ):
            raise OperationError(f"{node_id} is already landing", 409)
        repos = self.claims.repos_of(node_id)
        job = self._new_job(
            JobKind.MERGE, node_id, repos[0], self.claims.target_of(node_id, repos[0]), {}
        )
        self._launch(job)
        return job.id

    def start_sync(self, node_id: str, units: list[SyncUnit]) -> str:
        """One job merging each of `units` in turn, in the order the claim computed them."""
        if not units:
            raise OperationError(f"{node_id} needs no sync", 409)
        if not self.claims.hold_for_sync(node_id):
            raise OperationError(f"{node_id} is held: its sync was not started", 409)
        source, target, repo, _ = units[0]
        job = self._new_job(
            JobKind.SYNC,
            node_id,
            repo,
            target,
            {"units": [list(unit) for unit in units], "done": 0, "source": source},
        )
        self._spawn(job)
        return job.id

    def run(self, job_id: str) -> JobState:
        job = self._job(job_id)
        if job.state != JobState.RUNNING:
            return job.state
        with patient(lambda: self._waiting(job), self.sleep):
            job.pid = os.getpid()
            if not self.jobs.update(job):
                return self._state(job)
            with self._beating(job):
                try:
                    return self._sync(job) if job.kind == JobKind.SYNC else self._land(job)
                except SystemExit, KeyboardInterrupt:
                    # Stopped from outside (an expired or released lease): nothing else removes
                    # the worktree this job left, and no later job reuses its path.
                    self._discard(job, self._worktree_path(job))
                    raise
                except PatienceEnded:
                    # The lease lapsed or the job left `running` while a write waited: whoever
                    # ended it owns the job's record, and a park would overwrite it.
                    self._discard(job, self._worktree_path(job))
                    return self._state(job)
                except Exception as exc:
                    # Whatever stops a step stops the job for an agent: an exception let through
                    # would leave it `running` with no process left to end it. The traceback goes
                    # to the job's log.
                    _logger.exception("job %s stopped on an error", job.id)
                    stored = self._state(job)
                    if stored != JobState.RUNNING:
                        # A step that ended the job before a later write failed: parking it again
                        # would write a second row and overwrite the reason it stopped for.
                        if stored == JobState.NEEDS_AGENT:
                            self._repark(job)
                        return stored
                    detail = f"{type(exc).__name__}: {exc}\n{getattr(exc, 'stderr', '') or ''}"
                    return self._needs_agent(job, "error", error=detail.strip())

    def _waiting(self, job: Job) -> bool:
        """Reads only, so it never waits on the write lock it is asked about. A job this runner
        ended itself keeps its writes waiting: the park and the ledger follow the end."""
        if job.state == JobState.RUNNING and self._state(job) != JobState.RUNNING:
            return False
        lease = self.claims.runtime.get_lease(job.node_id)
        return lease is not None and lease_alive(
            lease.ttl_seconds, lease.last_heartbeat, datetime.now(tz=UTC)
        )

    def _repark(self, job: Job) -> None:
        # The step's own park may have failed before the lease lost its ttl, and a sweep would
        # then expire a job that is waiting for an agent.
        try:
            self.claims.park(job.node_id)
        except Exception:
            _logger.exception("job %s: parking its lease failed again", job.id)

    def _land(self, job: Job) -> JobState:
        steps = {MERGE_REF: self._build, CHECKS: self._gate, MERGE: self._merge_step}
        while True:
            assert job.step is not None, "a landing job always has a step"
            phase = JobPhase(step=job.step, started_at=self.clock())
            job.phases.append(phase)
            job.heartbeat = phase.started_at
            if not self.jobs.update(job):
                return self._state(job)
            nxt = steps[job.step](job)
            if isinstance(nxt, JobState):
                return nxt
            phase.ended_at = job.heartbeat = self.clock()
            phase.outcome = nxt
            job.step = nxt
            if not self.jobs.update(job):
                return self._state(job)

    def _merge_step(self, job: Job) -> str | JobState:
        """The move of the target and the success that ends the job: a branch the target already
        holds has nothing to move."""
        if not job.result.get("already_landed"):
            moved = self._push(job)
            if moved != PUSHED:
                return moved
        return self._verify(job)

    def _new_job(
        self, kind: JobKind, node_id: str, repo: str, target: str, result: dict[str, Any]
    ) -> Job:
        now = self.clock()
        return self.jobs.create(
            Job(
                kind=kind,
                node_id=node_id,
                repo=repo,
                target=target,
                state=JobState.RUNNING,
                step=MERGE_REF if kind == JobKind.MERGE else "start",
                result=result,
                heartbeat=now,
                started_at=now if kind == JobKind.MERGE else None,
            )
        )

    def _launch(self, job: Job) -> None:
        if not self.detach:
            return
        log = self._log(job)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            # The child records its own pid: a write from here could overwrite its first step.
            subprocess.Popen(
                [sys.executable, "-m", "taskmanager.engine.merge", "run", job.id]
                + ["--root", str(self.root)],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def _spawn(self, job: Job) -> JobState:
        """Launches `job`'s process; a launch that fails stops the job for an agent, so no job
        is left running with no process to end it."""
        try:
            self._launch(job)
        except OSError as exc:
            return self._needs_agent(job, "error", error=f"could not launch: {exc}")
        return JobState.RUNNING

    def _job(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise OperationError(f"job '{job_id}' not found", 404)
        return job

    @contextmanager
    def _beating(self, job: Job) -> Iterator[None]:
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    self.claims.heartbeat(job.node_id)
                    if job.kind == JobKind.MERGE:
                        job.heartbeat = self.clock()
                        self.jobs.beat(job.id, job.heartbeat)
                except Exception:
                    # One missed beat (a locked database) must not end them all: the lease would
                    # lapse mid-gate.
                    _logger.exception("heartbeat for %s failed", job.node_id)

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    @contextmanager
    def _part(self, job: Job, name: str, **fields: Any) -> Iterator[PhasePart]:
        """Times a piece of the phase the job is in, writing it when it opens and again when it
        closes. The caller sets `ok` and `timed_out` before the block ends. Outside a phase it
        yields a part nothing keeps."""
        phase = job.phases[-1] if job.phases and job.phases[-1].ended_at is None else None
        part = PhasePart.model_validate({"name": name, "started_at": self.clock(), **fields})
        if phase is None:
            yield part
            return
        phase.parts.append(part)
        self.jobs.update(job)
        began = self.monotonic()
        try:
            yield part
        except BaseException:
            part.ok = False
            raise
        finally:
            part.seconds = round(self.monotonic() - began, 1)
            self.jobs.update(job)

    def _verified(self, job: Job, ref: str) -> Verified:
        """The node's verification rows at `ref`, timed as the landing's `verify` part."""
        with self._part(job, "verify") as part:
            verified = self.claims.verify(job.node_id, ref, job.repo, ran_by=job.id)
            part.ok, part.timed_out = verified.passed, verified.timed_out
        return verified

    def _lock(self, job: Job) -> bool:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while not self.jobs.acquire_branch(job.repo, job.target, job.id):
            if time.monotonic() > deadline:
                return False
            time.sleep(1)
        return True

    def _end(self, job: Job, state: JobState, **result: Any) -> bool:
        """False when the job was expired under us (its lease swept or released): the node is no
        longer this job's to move. Whatever phase and part are open close at the instant the job
        ends, which is also a landing's `ended_at` once the state is terminal."""
        now = self.clock()
        for phase in job.phases:
            if phase.ended_at is not None:
                continue
            for part in phase.parts:
                if part.seconds is None:
                    part.seconds = round((now - part.started_at).total_seconds(), 1)
            phase.ended_at, phase.outcome = now, state.value
        if job.kind == JobKind.MERGE and state in TERMINAL:
            job.ended_at = now
        job.state = state
        job.result.update(result)
        job.heartbeat = now
        return self.jobs.set_state(job, LIVE)

    def _state(self, job: Job) -> JobState:
        current = self.jobs.get(job.id)
        return current.state if current is not None else job.state

    def _running(self, job: Job) -> bool:
        """Read just before a write nothing rolls back (a push, a branch swap): a job released
        or swept meanwhile must not land."""
        return self._state(job) == JobState.RUNNING

    def read_log(self, job_id: str, run: Literal["tip", "base", "verify"] | None = None) -> str:
        """The job's whole log, or only the gate run named `run`, headed with its commit; a
        `verify` run is the latest, since a resumed job verifies again."""
        log = self._log(self._job(job_id))
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        if run is None:
            return text
        marks = list(_RUN_HEADER.finditer(text))
        ends = [m.start() for m in marks[1:]] + [len(text)]
        runs = [
            (m.group(1) or m.group(2), text[m.start() : end].rstrip("\n"))
            for m, end in zip(marks, ends)
        ]
        found = [body for which, body in runs if which == run]
        if run == "verify":
            found = found[-1:]
        if not found:
            have = ", ".join(sorted({which for which, _ in runs})) or "none"
            raise OperationError(f"job '{job_id}' has no {run} run in its log; it has: {have}")
        return "\n".join(found) + "\n"

    def _log(self, job: Job) -> Path:
        return self.root / ".taskmanager" / "jobs" / f"{job.id}.log"

    def _dir(self, job: Job) -> Path:
        return self.root / job.repo

    def _subject(self, job: Job) -> str:
        return f"merge({job.node_id}): merge {self.claims.branch_of(job.node_id)} into {job.target}"

    def _merged_titles(self, job: Job) -> tuple[str, str]:
        """The subject prefixes of an earlier merge of the node's branch, in the wording of a merge
        made after the rename and of one made before it; git keeps both."""
        branch = self.claims.branch_of(job.node_id)
        return (
            f"merge({job.node_id}): merge {branch} into ",
            f"merge({job.node_id}): land {branch} on ",
        )

    def _worktree_path(self, job: Job, suffix: str = "") -> Path:
        name = f"{job.id}-{suffix}" if suffix else job.id
        return self.root / self.config.worktree_dir / "land" / name

    def _require_worktree(self, job: Job) -> str:
        if not job.worktree:
            raise OperationError(f"job {job.id} has no worktree at step {job.step}", 409)
        return job.worktree

    def _remove_worktree(self, job: Job) -> None:
        if job.worktree:
            self._discard(job, Path(job.worktree))
        job.worktree = None

    def _cut(
        self, job: Job, repo_dir: Path, worktree: Path, ref: str, sparse: tuple[str, ...] | None
    ) -> None:
        """A detached tree at `ref` checking out `sparse`, in place of whatever an earlier run of
        this job left there."""
        self._discard(job, worktree)
        gitops.cut_worktree(
            repo_dir,
            worktree,
            owner=CutOwner("job", job.id),
            branch=None,
            base=ref,
            new_branch=False,
            detach=True,
            sparse=sparse,
        )

    def _discard(self, job: Job, path: Path) -> None:
        """Drops one of this job's worktrees whatever state a crash or a hand deletion left it
        in. A folder git does not list at this path is the landing's own."""
        gitops.drop_worktree(
            self._dir(job),
            path,
            keep_work=False,
            alive=self.claims.ops.cut_alive,
            own=CutOwner("job", job.id),
        )

    def _render(self, gate: Gate, job: Job, worktree: Path) -> str:
        return gates.render(
            gate.command, worktree=str(worktree), node=job.node_id, repo=job.repo, target=job.target
        )

    def _merging(self, job: Job) -> str:
        if job.kind == JobKind.SYNC:
            return str(job.result["source"])
        return self.claims.branch_of(job.node_id)

    def _target_ref(self, job: Job) -> str:
        if self._at_top(job):
            gitops.fetch(self._dir(job), self.claims.ops.remote(job.repo), job.target)
        return self.claims.target_ref(job.node_id, job.repo)

    def _at_top(self, job: Job) -> bool:
        """The landing's target is its chain's top branch, which is pushed to the repository's
        remote, or to the repository itself when it has none; a container branch is local to the
        shared clone and moved in place."""
        return self.claims.ops.landing_parent(job.node_id) is None

    def _gate_config(self, repo: str, which: Literal["main", "parent"]) -> Gate | None:
        repo_config = self.config.repos.get(repo)
        return repo_config.gates.get(which) if repo_config is not None else None

    def _advisory(self, node_id: str) -> bool:
        """A rejection nobody below fixes lands where the parent's review sees it, so its own
        verifications are reported, not enforced."""
        node = self.claims.node(node_id)
        return node.review and not node.fix and node.outcome == Outcome.REJECT
