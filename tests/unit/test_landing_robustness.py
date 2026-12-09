import runpy
import shutil
import signal
import sqlite3
import sys
import threading
from pathlib import Path

import pytest
from lifecycle_estate import add
from support.clock import FakeClock
from support.owned import job_tok
from support.repos import git
from test_gate_attribution import PATTERN, claimed, open_estate

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine import gates
from taskmanager.engine import landing as landing_module
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.gates import GateRun
from taskmanager.engine.git import worktree_entries
from taskmanager.engine.landing import Landing
from taskmanager.engine.landing import jobs as jobs_module
from taskmanager.engine.operations import OperationError

GATE = Gate(command="true", failing_pattern=PATTERN, timeout=60)


def cache_of(claims: Claims) -> CacheRepository:
    return CacheRepository(claims.nodes.db)


def parked_on_error(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Claims, Landing, str, Path]:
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

    class Stub:
        def run(self, _job_id: str) -> JobState:
            seen.append(signal.getsignal(signal.SIGTERM))
            return JobState.SUCCEEDED

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(Landing, "open", lambda _root, actor=None: Stub())
    try:
        landing_module.main(["run", "job-1", "--root", str(tmp_path)])
    finally:
        signal.signal(signal.SIGTERM, previous)

    handler = seen[0]
    assert callable(handler)
    with pytest.raises(SystemExit) as stopped:
        handler(signal.SIGTERM, None)
    assert stopped.value.code == 128 + signal.SIGTERM


def test_the_landing_module_run_as_a_script_exits_with_the_status_of_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Stub:
        def run(self, _job_id: str) -> JobState:
            return JobState.SUCCEEDED

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(Landing, "open", lambda _root, actor=None: Stub())
    monkeypatch.setattr(sys, "argv", ["landing", "run", "job-1", "--root", str(tmp_path)])
    try:
        with pytest.raises(SystemExit) as exit_:
            runpy.run_module("taskmanager.engine.landing", run_name="__main__")
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert exit_.value.code == 0
    assert capsys.readouterr().out.strip() == str(JobState.SUCCEEDED)


def test_a_failed_heartbeat_does_not_end_the_ones_after_it(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = open_estate(estate, GATE)
    landing = Landing(claims.root, claims.config, claims, cache_of(claims), claims.jobs, False)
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
            kind=JobKind.LAND,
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
    landing = Landing(claims.root, claims.config, claims, cache_of(claims), claims.jobs, False)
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
    clock.into("taskmanager.engine.landing.jobs", "taskmanager.engine.landing.gate")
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

    landing = Landing(claims.root, claims.config, claims, cache, claims.jobs, False, sleep=sleep)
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
