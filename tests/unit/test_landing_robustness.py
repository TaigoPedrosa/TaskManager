import fcntl
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from lifecycle_estate import add, unsynced  # noqa: F401
from support.clock import FakeClock
from support.owned import job_tok
from support.repos import git
from test_gate_attribution import PATTERN, claimed, open_estate
from test_landing_push_lock import feature, landing_job
from test_landing_push_lock import setup as push_estate

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import Job, NodeVerification
from taskmanager.core.status import JobKind, JobState
from taskmanager.db import connection
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.utils import to_db_timestamp
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine import merge as merge_runner
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.gates import GateRun
from taskmanager.engine.git import worktree_entries
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge import jobs as jobs_module
from taskmanager.engine.merge import push as push_module
from taskmanager.engine.operations import OperationError

GATE = Gate(command="true", failing_pattern=PATTERN, timeout=60)


def cache_of(claims: Claims) -> CacheRepository:
    return CacheRepository(claims.nodes.db)


def parked_on_error(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Claims, MergeJobs, str, Path]:
    """A landing that stopped with reason `error` after its worktree was added, handed to an
    agent; its gate step works again on the next try."""
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    real_gate = landing._gate
    failures: list[int] = []

    def gate(job: Job) -> str | JobState:
        if not failures:
            failures.append(1)
            raise RuntimeError("boom")
        return real_gate(job)

    monkeypatch.setattr(landing, "_gate", gate)
    assert landing.run(job_id) == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "error" and job.worktree
    claims.start("T1", "agent", "s1")
    return claims, landing, job_id, Path(job.worktree)


def test_a_resume_that_loses_the_swap_leaves_the_winners_worktree_in_place(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, job_id, worktree = parked_on_error(estate, monkeypatch)
    own = claims.own

    def own_then_lose(*args: object, **kwargs: object) -> object:
        # The other resume wins its swap between this one's read and its own.
        owned = own(*args, **kwargs)  # type: ignore[arg-type]
        winner = claims.jobs.get(job_id)
        assert winner is not None
        winner.state = JobState.RUNNING
        assert claims.jobs.set_state(winner, {JobState.NEEDS_AGENT})
        return owned

    monkeypatch.setattr(claims, "own", own_then_lose)

    with pytest.raises(OperationError, match="moved while it was being resumed"):
        landing.resume(job_id, token=job_tok(landing, job_id))

    assert worktree.exists()


def test_a_resume_from_error_restarts_when_the_worktree_was_replaced_by_hand(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claims, landing, job_id, worktree = parked_on_error(estate, monkeypatch)
    shutil.rmtree(worktree)
    worktree.mkdir()

    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.SUCCEEDED


def test_a_landing_stopped_from_outside_removes_its_worktree(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})

    def stopped(_job: Job) -> str:
        raise SystemExit(143)

    monkeypatch.setattr(landing, "_gate", stopped)
    worktree = claims.root / claims.config.worktree_dir / "land" / job_id

    with pytest.raises(SystemExit):
        landing.run(job_id)

    assert not worktree.exists()
    assert str(worktree) not in git(claims.root / "api", "worktree", "list")


def test_the_landing_process_turns_sigterm_into_an_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []
    monkeypatch.setattr(connection, "_STOP", threading.Event())

    class Stub:
        claims = SimpleNamespace(close=lambda: None)

        def run(self, _job_id: str) -> JobState:
            seen.append(signal.getsignal(signal.SIGTERM))
            return JobState.SUCCEEDED

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(MergeJobs, "open", lambda _root, actor=None: Stub())
    try:
        merge_runner.main(["run", "job-1", "--root", str(tmp_path)])
    finally:
        signal.signal(signal.SIGTERM, previous)

    handler = seen[0]
    assert callable(handler)
    assert not connection._STOP.is_set()
    with pytest.raises(SystemExit) as stopped:
        handler(signal.SIGTERM, None)
    assert stopped.value.code == 128 + signal.SIGTERM
    assert connection._STOP.is_set()


def test_the_landing_module_run_as_a_script_exits_with_the_status_of_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Stub:
        claims = SimpleNamespace(close=lambda: None)

        def run(self, _job_id: str) -> JobState:
            return JobState.SUCCEEDED

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(MergeJobs, "open", lambda _root, actor=None: Stub())
    monkeypatch.setattr(sys, "argv", ["landing", "run", "job-1", "--root", str(tmp_path)])
    try:
        with pytest.raises(SystemExit) as exit_:
            runpy.run_module("taskmanager.engine.merge", run_name="__main__")
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert exit_.value.code == 0
    assert capsys.readouterr().out.strip() == str(JobState.SUCCEEDED)


def test_a_failed_heartbeat_does_not_end_the_ones_after_it(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = open_estate(estate, GATE)
    landing = MergeJobs(claims.root, claims.config, claims, cache_of(claims), claims.jobs, False)
    beats: list[str] = []
    second = threading.Event()

    def heartbeat(node_id: str) -> None:
        beats.append(node_id)
        if len(beats) == 1:
            raise sqlite3.OperationalError("database is locked")
        second.set()

    monkeypatch.setattr(jobs_module, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(claims, "heartbeat", heartbeat)

    with landing._beating(Job(kind=JobKind.SYNC, node_id="T1", repo="api", target="main")):
        assert second.wait(timeout=10)


def baseline_job(claims: Claims) -> Job:
    add(claims, "T1")
    return claims.jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T1",
            repo="api",
            target="main",
            step="gate",
            worktree=str(claims.root / "api"),
            result={"base_sha": git(claims.root / "api", "rev-parse", "origin/main")},
        )
    )


@pytest.mark.parametrize(
    ("run", "is_cached"),
    [
        (GateRun(1, None, "build failed"), False),
        (GateRun(124, None, "timed out", timed_out=True), False),
        (GateRun(0, None, "ok"), True),
        (GateRun(1, frozenset({"s::a"}), "red"), True),
    ],
    ids=["red outside the tests", "timed out", "green", "red naming its tests"],
)
def test_a_baseline_is_cached_only_when_it_says_what_the_target_does(
    estate: Path, monkeypatch: pytest.MonkeyPatch, run: GateRun, is_cached: bool
) -> None:
    claims = open_estate(estate, GATE)
    landing = MergeJobs(claims.root, claims.config, claims, cache_of(claims), claims.jobs, False)
    monkeypatch.setattr(landing, "_run_gate", lambda *_args, **_kwargs: run)
    job = baseline_job(claims)

    assert landing._baseline(job, GATE) == run

    stored = landing.cache.get_baseline(
        "api", str(job.result["base_sha"]), gates.template_hash(GATE)
    )
    assert (stored is not None) is is_cached


@pytest.mark.parametrize("served", [True, False], ids=["served-while-waiting", "past-deadline"])
def test_a_baseline_another_landing_runs_is_waited_for_on_the_landing_s_clock(
    estate: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, served: bool
) -> None:
    clock.into("taskmanager.engine.merge.jobs", "taskmanager.engine.merge.gate")
    claims = open_estate(estate, GATE)
    cache = cache_of(claims)
    job = baseline_job(claims)
    sha, key = str(job.result["base_sha"]), gates.template_hash(GATE)
    other = claims.jobs.create(job.model_copy(update={"id": ""}))
    assert claims.jobs.acquire_branch("api", f"baseline/{sha}/{key}", other.id)
    theirs, ours = GateRun(1, frozenset({"s::a"}), "theirs"), GateRun(0, None, "ours")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.advance(seconds)
        if served:
            cache.put_baseline("api", sha, key, theirs)

    landing = MergeJobs(claims.root, claims.config, claims, cache, claims.jobs, False, sleep=sleep)
    monkeypatch.setattr(landing, "_run_gate", lambda *_args, **_kwargs: ours)

    found = landing._baseline(job, GATE)

    assert found == (theirs if served else ours)
    assert len(waits) == (1 if served else GATE.timeout + jobs_module.LOCK_WAIT_SECONDS + 1)


def test_a_resumed_landing_drops_its_own_locked_cut(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    api = claims.root / "api"
    worktree = claims.root / claims.config.worktree_dir / "land" / job_id
    git(
        api,
        "worktree",
        "add",
        "-q",
        "--no-checkout",
        "--lock",
        "--reason",
        f"tm cut job {job_id}",
        "--detach",
        str(worktree),
        "HEAD",
    )
    (worktree / "partial.py").write_text("x")
    real_gate = landing._gate
    seen: list[tuple[str | None, bool]] = []

    def gate(job: Job) -> str | JobState:
        entry = next(e for e in worktree_entries(api) if e.path == worktree.resolve())
        seen.append((entry.locked, (worktree / "partial.py").exists()))
        return real_gate(job)

    monkeypatch.setattr(landing, "_gate", gate)

    assert landing.run(job_id) == JobState.SUCCEEDED
    assert seen == [(None, False)]


class Holder:
    """A second connection that takes the write lock of `state.db` when `take` runs."""

    def __init__(self, root: Path) -> None:
        self.conn = sqlite3.connect(root / ".taskmanager" / "state.db", isolation_level=None)

    def take(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def release(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def lapse_lease(self, node_id: str) -> None:
        self.conn.execute("COMMIT")
        old = datetime(2000, 1, 1, tzinfo=UTC)
        self.conn.execute(
            "UPDATE leases SET last_heartbeat = ? WHERE task_id = ?",
            (to_db_timestamp(old), node_id),
        )
        self.conn.execute("BEGIN IMMEDIATE")


@pytest.fixture
def holder(estate: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Holder]:
    monkeypatch.setattr(connection, "_STOP", threading.Event())
    monkeypatch.setattr(connection, "PATIENT_TRY", 0)
    held = Holder(estate)
    yield held
    held.release()
    held.conn.close()


def lock_after_gate(
    landing: MergeJobs, holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> list[Job]:
    """Takes the write lock as the gate step returns; the job as it was stored just before."""
    real_gate = landing._gate
    before: list[Job] = []

    def gate(job: Job) -> str | JobState:
        result = real_gate(job)
        stored = landing.jobs.get(job.id)
        assert stored is not None
        before.append(stored)
        holder.take()
        return result

    monkeypatch.setattr(landing, "_gate", gate)
    return before


def parked_entries(claims: Claims, node_id: str) -> list[object]:
    return [
        e
        for e in claims.ops.ledger_repo.after(0)
        if e.command == "job parked" and e.target_id == node_id
    ]


def test_a_landing_that_finds_the_write_lock_held_after_its_gate_waits_and_succeeds(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    lock_after_gate(landing, holder, monkeypatch)
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 2:
            holder.release()

    landing.sleep = sleep

    assert landing.run(job_id) == JobState.SUCCEEDED

    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.SUCCEEDED
    assert "error" not in job.result
    assert len(pauses) == 2
    assert parked_entries(claims, "T1") == []


def test_a_stop_written_while_the_write_lock_is_held_is_recorded_once_it_frees(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.FILE_EXISTS,
            target_path="api/missing.py",
        )
    )
    real_end = landing._end
    taken: list[bool] = []

    def end(job: Job, state: JobState, **result: str) -> bool:
        if not taken:
            taken.append(True)
            holder.take()
        return real_end(job, state, **result)

    monkeypatch.setattr(landing, "_end", end)
    landing.sleep = lambda _seconds: holder.release()

    assert landing.run(job_id) == JobState.OWN_DEFECT

    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.OWN_DEFECT
    assert "finding" in job.result and "error" not in job.result
    assert parked_entries(claims, "T1") == []


def test_a_landing_whose_lease_lapses_while_it_waits_ends_without_parking(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    before = lock_after_gate(landing, holder, monkeypatch)
    landing.sleep = lambda _seconds: holder.lapse_lease("T1")
    worktree = claims.root / claims.config.worktree_dir / "land" / job_id

    assert landing.run(job_id) == JobState.RUNNING

    assert claims.jobs.get(job_id) == before[0]
    assert not worktree.exists()
    assert str(worktree) not in git(claims.root / "api", "worktree", "list")
    assert parked_entries(claims, "T1") == []


def test_a_landing_stopped_while_it_waits_writes_nothing_more_and_drops_its_worktree(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    lock_after_gate(landing, holder, monkeypatch)
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        connection.stop_waiting()
        raise SystemExit(143)

    landing.sleep = sleep
    worktree = claims.root / claims.config.worktree_dir / "land" / job_id

    with pytest.raises(SystemExit):
        landing.run(job_id)

    assert len(pauses) == 1
    assert holder.conn.in_transaction
    assert not worktree.exists()


def test_a_landing_that_ended_its_job_waits_out_the_lock_for_the_park_that_follows(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.FILE_EXISTS,
            target_path="api/missing.py",
        )
    )
    real_end = landing._end

    def end(job: Job, state: JobState, **result: str) -> bool:
        ended = real_end(job, state, **result)
        holder.take()
        return ended

    monkeypatch.setattr(landing, "_end", end)
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        holder.release()

    landing.sleep = sleep

    assert landing.run(job_id) == JobState.OWN_DEFECT

    assert pauses
    job = claims.jobs.get(job_id)
    assert job is not None and job.state == JobState.OWN_DEFECT


def test_a_write_that_meets_the_lock_after_the_stop_ends_the_run_not_with_a_busy_error(
    estate: Path, monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    claims = open_estate(estate, GATE)
    landing, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    lock_after_gate(landing, holder, monkeypatch)
    worktree = claims.root / claims.config.worktree_dir / "land" / job_id

    def sleep(_seconds: float) -> None:
        connection.stop_waiting()

    landing.sleep = sleep

    assert landing.run(job_id) == JobState.RUNNING
    assert not worktree.exists()


def hold_push_lock(claims: Claims) -> Path:
    lock = claims.root / ".taskmanager" / "locks" / "push-api-main"
    lock.parent.mkdir(parents=True, exist_ok=True)
    return lock


@pytest.mark.usefixtures("unsynced")
def test_a_branch_move_never_waits_on_the_push_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = push_estate(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    job_ = landing_job(claims, tree, "push")
    monkeypatch.setattr(landing, "_at_top", lambda _job: False)
    monkeypatch.setattr(push_module, "PUSH_LOCK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(push_module, "PUSH_LOCK_POLL_SECONDS", 0.01)

    with hold_push_lock(claims).open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        step = landing._move_branch(job_, tree, "pushed", "merge", "checks")

    assert step == "pushed"
    assert gitops.rev_parse(repo, "main") == gitops.rev_parse(tree, "HEAD")


@pytest.mark.usefixtures("unsynced")
def test_a_top_landing_without_a_remote_still_takes_the_push_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = push_estate(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    monkeypatch.setattr(push_module, "PUSH_LOCK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(push_module, "PUSH_LOCK_POLL_SECONDS", 0.01)
    pushed: list[object] = []
    monkeypatch.setattr(gitops, "push", lambda *a, **_k: pushed.append(a))

    with hold_push_lock(claims).open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        run = landing._publish(landing_job(claims, tree, "push"), tree, None, None)

    assert run.returncode == 1
    assert "waiting for another push into main" in run.stderr
    assert pushed == []


@pytest.mark.usefixtures("unsynced")
def test_a_failed_branch_move_restores_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = push_estate(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    job_ = landing_job(claims, tree, "push")
    head = gitops.rev_parse(repo, "HEAD")
    monkeypatch.setattr(landing, "_at_top", lambda _job: False)

    def half_applied(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        git(repo, "read-tree", "-u", "--reset", gitops.rev_parse(tree, "HEAD"))
        return subprocess.CompletedProcess([], 1, "", "lost")

    monkeypatch.setattr(gitops, "push", half_applied)

    landing._move_branch(job_, tree, "pushed", "merge", "checks")

    assert git(repo, "status", "--porcelain") == ""
    assert gitops.rev_parse(repo, "HEAD") == head
    assert not (repo / "a.txt").exists()
