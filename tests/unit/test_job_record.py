import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate, on_branch, unsynced  # noqa: F401
from support.closing import closed_with_test

from taskmanager.core.durations import duration
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import Job, JobPhase, NodeVerification, PhasePart
from taskmanager.core.status import JobKind, JobState, Outcome, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.sweep import expire_jobs
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge import jobs as jobs_module
from taskmanager.engine.merge import push as push_module

pytestmark = pytest.mark.usefixtures("unsynced")

T0 = datetime(2026, 1, 1, tzinfo=UTC)
TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def part(name: str, seconds: float | None, **fields: object) -> PhasePart:
    return PhasePart.model_validate(
        {"name": name, "started_at": at(10), "seconds": seconds, "ok": True, **fields}
    )


def phase(
    step: str, start: float, end: float | None, outcome: str | None, *parts: PhasePart
) -> JobPhase:
    return JobPhase(
        step=step,
        started_at=at(start),
        ended_at=None if end is None else at(end),
        outcome=outcome,
        parts=list(parts),
    )


def job_of(state: JobState, *phases: JobPhase, ended: float | None = None) -> Job:
    return Job(
        id="land-000000000001",
        kind=JobKind.MERGE,
        node_id="N",
        repo=".",
        target="main",
        state=state,
        heartbeat=at(30),
        started_at=at(0),
        ended_at=None if ended is None else at(ended),
        phases=list(phases),
    )


class Ticking:
    """A clock each read of moves one second on, so every instant the record holds differs."""

    def __init__(self) -> None:
        self.wall = 0.0
        self.mono = 0.0

    def now(self) -> datetime:
        self.wall += 1
        return at(self.wall)

    def monotonic(self) -> float:
        self.mono += 0.5
        return self.mono


def test_a_parked_landing_counts_active_parked_gate_and_lock_time_from_its_phases() -> None:
    job = job_of(
        JobState.NEEDS_AGENT,
        phase("start", 0, 10, "gate"),
        phase(
            "gate",
            10,
            30,
            "needs_agent",
            part("gate_tip", 12.0),
            part("gate_base", 3.0, served="ran"),
            part("lock_wait", 2.0, lock="branch"),
        ),
    )

    assert (job.active_seconds(at(100)), job.parked_seconds(at(100))) == (30, 70)
    assert (job.gate_seconds(), job.lock_seconds()) == (15, 2)


def test_a_resumed_landing_parks_until_its_next_phase_and_an_ended_one_until_its_end() -> None:
    resumed = job_of(
        JobState.SUCCEEDED,
        phase("gate", 0, 10, "needs_agent"),
        phase("gate", 40, 50, "succeeded"),
        ended=50,
    )
    abandoned = job_of(JobState.EXPIRED, phase("gate", 0, 10, "needs_agent"), ended=25)
    stopped = job_of(JobState.FAILED, phase("gate", 0, 10, "needs_agent"))

    assert resumed.parked_seconds(at(500)) == 30
    assert abandoned.parked_seconds(at(500)) == 15
    assert stopped.parked_seconds(at(500)) == 0


def test_a_running_landing_counts_its_open_phase_to_now_and_a_stopped_one_does_not() -> None:
    running = job_of(JobState.RUNNING, phase("gate", 10, None, None))
    stopped = job_of(JobState.EXPIRED, phase("gate", 10, None, None))

    assert running.active_seconds(at(40)) == 30
    assert stopped.active_seconds(at(40)) == 0


def test_a_landing_with_no_phases_or_no_such_part_holds_no_time() -> None:
    bare = job_of(JobState.RUNNING)
    ungated = job_of(JobState.SUCCEEDED, phase("start", 0, 5, "gate"), ended=5)

    assert (bare.active_seconds(at(9)), bare.parked_seconds(at(9))) == (None, None)
    assert (bare.gate_seconds(), bare.lock_seconds()) == (None, None)
    assert (ungated.gate_seconds(), ungated.lock_seconds()) == (None, None)
    assert ungated.active_seconds(at(9)) == 5


def test_a_part_still_running_counts_no_seconds_yet() -> None:
    job = job_of(JobState.RUNNING, phase("gate", 0, None, None, part("gate_tip", None)))

    assert job.gate_seconds() == 0


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(None, ""), (0.4, "0s"), (45, "45s"), (723, "12m 03s"), (3720, "1h 02m")],
)
def test_a_duration_prints_as_seconds_minutes_or_hours(seconds: float | None, text: str) -> None:
    assert duration(seconds) == text


@pytest.fixture
def jobs(estate: Path) -> JobRepository:
    from taskmanager.core.enums import NodeKind
    from taskmanager.core.models import Node
    from taskmanager.db.connection import DatabaseManager
    from taskmanager.db.node_repo import NodeRepository

    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    NodeRepository(db).save_node(Node(id="N", kind=NodeKind.TASK, title="N"))
    return JobRepository(db)


def test_a_landings_times_phases_and_parts_read_back_as_written(jobs: JobRepository) -> None:
    written = job_of(
        JobState.RUNNING,
        phase("gate", 10, None, None, part("gate_tip", None, timed_out=True)),
    )
    created = jobs.create(written)

    assert jobs.get(created.id) == written


def test_a_job_with_no_times_reads_back_null_never_now(jobs: JobRepository) -> None:
    created = jobs.create(Job(kind=JobKind.SYNC, node_id="N", repo=".", target="main"))
    read = jobs.get(created.id)

    assert read is not None
    assert (read.started_at, read.ended_at, read.phases) == (None, None, [])


def test_a_progress_write_never_moves_a_newer_heartbeat_back(jobs: JobRepository) -> None:
    created = jobs.create(job_of(JobState.RUNNING))
    assert jobs.beat(created.id, at(90))

    older = created.model_copy(update={"heartbeat": at(50)})
    assert jobs.update(older)
    assert jobs.set_state(older, {JobState.RUNNING})

    stored_job = jobs.get(created.id)
    assert stored_job is not None and stored_job.heartbeat == at(90)


def test_a_beat_moves_a_running_job_only(jobs: JobRepository) -> None:
    parked = jobs.create(job_of(JobState.NEEDS_AGENT))

    assert not jobs.beat(parked.id, at(99))
    read = jobs.get(parked.id)
    assert read is not None and read.heartbeat == at(30)


def test_expiring_a_landing_closes_its_open_phase_and_part_at_the_last_heartbeat(
    jobs: JobRepository,
) -> None:
    created = jobs.create(
        job_of(
            JobState.RUNNING,
            phase("start", 0, 4, "gate"),
            phase("gate", 10, None, None, part("gate_tip", None)),
        )
    )

    assert jobs.expire(created.id, at(500))

    read = jobs.get(created.id)
    assert read is not None
    assert (read.state, read.ended_at) == (JobState.EXPIRED, at(500))
    closed = read.phases[1]
    assert (closed.ended_at, closed.outcome) == (at(30), "expired")
    assert closed.parts[0].seconds == 20.0
    assert read.phases[0].outcome == "gate"


def test_expiring_a_landing_whose_part_opened_after_the_last_heartbeat_records_no_negative_time(
    jobs: JobRepository,
) -> None:
    opened = PhasePart.model_validate({"name": "gate_tip", "started_at": at(40)})
    created = jobs.create(job_of(JobState.RUNNING, phase("gate", 10, None, None, opened)))

    assert jobs.expire(created.id, at(500))

    read = jobs.get(created.id)
    assert read is not None
    assert read.phases[0].ended_at == at(40)
    assert read.phases[0].parts[0].seconds == 0.0
    assert read.gate_seconds() == 0.0


def test_expiring_a_parked_landing_leaves_its_closed_phases_and_ends_it(
    jobs: JobRepository,
) -> None:
    created = jobs.create(job_of(JobState.NEEDS_AGENT, phase("gate", 10, 20, "needs_agent")))

    assert jobs.expire(created.id, at(500))

    read = jobs.get(created.id)
    assert read is not None and read.phases[0].ended_at == at(20)
    assert read.parked_seconds(at(900)) == 480


def test_expiring_a_sync_or_an_ended_job_stamps_no_end_and_changes_nothing(
    jobs: JobRepository,
) -> None:
    sync = jobs.create(Job(kind=JobKind.SYNC, node_id="N", repo=".", target="main"))
    done = jobs.create(job_of(JobState.SUCCEEDED, ended=5))

    assert jobs.expire(sync.id, at(500))
    assert not jobs.expire(done.id, at(500))
    assert not jobs.expire("land-missing", at(500))

    read = jobs.get(sync.id)
    assert read is not None and (read.state, read.ended_at) == (JobState.EXPIRED, None)
    kept = jobs.get(done.id)
    assert kept is not None and kept.state == JobState.SUCCEEDED


def test_a_restored_landing_keeps_its_times_and_no_fold_takes_it_for_a_landing_here(
    jobs: JobRepository,
) -> None:
    real = jobs.create(job_of(JobState.SUCCEEDED, ended=5).model_copy(update={"id": "land-real"}))
    exported = job_of(JobState.SUCCEEDED, phase("start", 0, 4, "gate"), ended=5).model_copy(
        update={"id": "land-restored", "step": "verify", "pid": 7}
    )

    jobs.restore(exported)

    read = jobs.get("land-restored")
    assert read is not None
    assert (read.started_at, read.ended_at, read.phases) == (at(0), at(5), exported.phases)
    assert (read.step, read.worktree, read.pid) == (None, None, None)
    assert read.result == {"restored": True}
    assert [j.id for j in jobs.succeeded_land_jobs("N", ".")] == [real.id]


@pytest.fixture
def clock_estate(tmp_path: Path) -> tuple[Claims, MergeJobs, Ticking]:
    config = ProjectConfig(repos={"api": RepoConfig(push=True, gates={"main": TRUE})})
    claims = make_estate(tmp_path, config=config)
    ticking = Ticking()
    landing = MergeJobs(
        claims.root,
        claims.config,
        claims,
        CacheRepository(claims.nodes.db),
        claims.jobs,
        detach=False,
        sleep=lambda _seconds: None,
        clock=ticking.now,
        monotonic=ticking.monotonic,
    )
    return claims, landing, ticking


def reviewed(claims: Claims) -> None:
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", "tm/T1", "feature.py", "x = 1\n")
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.FILE_EXISTS,
            target_path="api/feature.py",
        )
    )


def land(claims: Claims, landing: MergeJobs) -> tuple[str, JobState]:
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None, started.reason
    return started.job, landing.run(started.job)


def test_a_landing_records_each_phase_and_its_timed_parts_and_ends_when_its_last_phase_closes(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    reviewed(claims)

    job_id, state = land(claims, landing)

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None
    assert [(p.step, p.outcome) for p in job.phases] == [
        ("merge-ref", "checks"),
        ("checks", "merge"),
        ("merge", "succeeded"),
    ]
    assert [[q.name for q in p.parts] for p in job.phases] == [
        [],
        ["verify", "gate_tip"],
        ["push"],
    ]
    assert all(q.seconds is not None and q.ok for p in job.phases for q in p.parts)
    assert job.started_at is not None and job.started_at < job.phases[0].started_at
    assert job.ended_at == job.phases[-1].ended_at
    assert all(a.ended_at <= b.started_at for a, b in zip(job.phases, job.phases[1:]))  # type: ignore[operator]


def test_a_landing_that_adds_nothing_runs_its_rows_on_the_target_as_a_verify_part_of_its_last_phase(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    api = claims.root / "api"
    on_branch(api, "tm/T1", "feature.py", "x = 1\n")
    on_branch(api, "tm/T1", "feature.py", None)

    job_id, state = land(claims, landing)

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None
    last = job.phases[-1]
    assert (last.step, [(q.name, q.ok) for q in last.parts]) == ("merge", [("verify", True)])


def test_a_stop_for_an_agent_closes_the_phase_and_the_part_it_stopped_in_without_ending_the_job(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    reviewed(claims)
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None
    job = claims.jobs.get(started.job)
    assert job is not None
    job.phases.append(JobPhase(step="checks", started_at=at(1), parts=[part("gate_tip", None)]))

    assert landing._needs_agent(job, "error") == JobState.NEEDS_AGENT

    stopped = claims.jobs.get(job.id)
    assert stopped is not None
    closed = stopped.phases[0]
    assert (closed.outcome, closed.ended_at is not None) == ("needs_agent", True)
    assert closed.parts[0].seconds is not None
    assert stopped.ended_at is None


def test_a_defect_ends_the_landing_at_the_instant_its_phase_closes(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    reviewed(claims)
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None
    job = claims.jobs.get(started.job)
    assert job is not None
    job.phases.append(JobPhase(step="checks", started_at=at(1)))

    assert landing._own_defect(job, "red") == JobState.OWN_DEFECT

    ended = claims.jobs.get(job.id)
    assert ended is not None
    assert ended.ended_at == ended.phases[0].ended_at
    assert ended.phases[0].outcome == "own_defect"


def test_a_sync_job_records_no_phase_and_no_start(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)

    sync = landing._new_job(JobKind.SYNC, "T1", "api", "main", {})
    with landing._part(sync, "verify") as timed:
        timed.ok = True

    read = claims.jobs.get(sync.id)
    assert read is not None and (read.started_at, read.phases) == (None, [])


def test_a_part_that_raises_closes_not_ok_and_the_error_goes_on(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    job = landing._new_job(JobKind.MERGE, "T1", "api", "main", {})
    job.phases.append(JobPhase(step="checks", started_at=at(1)))

    with pytest.raises(RuntimeError), landing._part(job, "gate_tip"):
        raise RuntimeError("gate crashed")

    kept = claims.jobs.get(job.id)
    assert kept is not None
    assert (kept.phases[0].parts[0].ok, kept.phases[0].parts[0].seconds) == (False, 0.5)


def test_a_running_landings_beat_moves_the_stored_heartbeat_with_the_leases(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    job = landing._new_job(JobKind.MERGE, "T1", "api", "main", {})
    before = job.heartbeat
    seen = threading.Event()
    monkeypatch.setattr(jobs_module, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(claims, "heartbeat", lambda _node: seen.set())

    with landing._beating(job):
        assert seen.wait(timeout=10)
        deadline = threading.Event()
        for _ in range(500):
            stored_job = claims.jobs.get(job.id)
            if stored_job is not None and stored_job.heartbeat > before:
                break
            deadline.wait(0.02)

    moved = claims.jobs.get(job.id)
    assert moved is not None and moved.heartbeat > before


def base_job(claims: Claims, landing: MergeJobs) -> Job:
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    api = claims.root / "api"
    job = landing._new_job(JobKind.MERGE, "T1", "api", "main", {})
    job.worktree = str(api)
    job.result["base_sha"] = gitops.rev_parse(api, "HEAD")
    job.phases.append(JobPhase(step="checks", started_at=at(1)))
    return job


def test_a_baseline_run_is_timed_as_ran_then_cached_and_a_wait_for_another_runs_result_as_waited(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)

    landing._baseline(job, TRUE)
    landing._baseline(job, TRUE)
    key = gates.baseline_key(TRUE, gitops.cone_of(Path(job.worktree or "")))
    sha = str(job.result["base_sha"])
    other = claims.jobs.create(Job(kind=JobKind.MERGE, node_id="T1", repo="api", target="main"))
    claims.jobs.acquire_branch("api", f"baseline/{sha}/{key}", other.id)
    cache = landing.cache
    cache_get = cache.get_baseline
    calls: list[int] = []

    def late(repo: str, at_sha: str, at_key: str):  # type: ignore[no-untyped-def]
        calls.append(1)
        return None if len(calls) < 3 else cache_get(repo, at_sha, at_key)

    cache.get_baseline = late  # type: ignore[method-assign]
    landing._baseline(job, TRUE)

    served = [q.served for q in job.phases[0].parts if q.name == "gate_base"]
    assert served == ["ran", "cached", "waited"]
    assert all(q.ok for q in job.phases[0].parts)


def test_a_baseline_killed_at_its_timeout_is_timed_out_and_not_ok(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    timed_out = gates.GateRun(124, None, "", timed_out=True)
    monkeypatch.setattr(landing, "_run_gate", lambda *args, **kwargs: timed_out)

    landing._baseline(job, TRUE)

    (kept,) = job.phases[0].parts
    assert (kept.name, kept.served, kept.ok, kept.timed_out) == ("gate_base", "ran", False, True)


def test_a_rerun_is_timed_as_a_gate_rerun_part_that_counts_in_the_gate_seconds(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    gate = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, rerun="true {failing}")
    monkeypatch.setattr(landing, "_run_gate", lambda *args, **kwargs: gates.GateRun(1, None, ""))

    landing._rerun(job, gate, Path(job.worktree or ""), {"a::b"})

    (kept,) = job.phases[0].parts
    assert (kept.name, kept.ok, kept.seconds) == ("gate_rerun", False, 0.5)
    assert job.gate_seconds() == 0.5


def ran(code: int) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["git", "push"], code, "", "")


def test_a_push_to_the_local_repository_times_its_lock_wait_and_its_push(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    monkeypatch.setattr(gitops, "push", lambda *args, **kwargs: ran(0))

    run = landing._publish(job, claims.root / "api", None, None)

    assert run.returncode == 0
    waits = [(q.name, q.lock, q.ok) for q in job.phases[0].parts]
    assert waits == [("lock_wait", "push", True), ("push", None, True)]


def test_a_push_that_never_gets_the_push_lock_ends_its_wait_not_ok_and_pushes_nothing(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    monkeypatch.setattr(MergeJobs, "_acquire", staticmethod(lambda _held: False))

    run = landing._publish(job, claims.root / "api", None, None)

    assert run.returncode == 1
    assert [(q.name, q.ok) for q in job.phases[0].parts] == [("lock_wait", False)]


def test_a_push_to_a_remote_is_a_push_part_with_its_exit_code(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    monkeypatch.setattr(gitops, "push", lambda *args, **kwargs: ran(1))

    run = landing._publish(job, claims.root / "api", "origin", None)

    assert run.returncode == 1
    assert [(q.name, q.ok) for q in job.phases[0].parts] == [("push", False)]


def test_a_branch_move_that_never_gets_the_branch_lock_parks_after_a_not_ok_lock_wait(
    clock_estate: tuple[Claims, MergeJobs, Ticking], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    job.worktree = None
    monkeypatch.setattr(landing, "_lock", lambda _job: False)

    assert (
        landing._move_branch(job, claims.root / "api", "done", "merge", "checks")
        == JobState.CONDITION_UNMET
    )

    (kept,) = job.phases[0].parts
    assert (kept.name, kept.lock, kept.ok) == ("lock_wait", "branch", False)


@pytest.mark.parametrize(
    ("hook", "ok", "timed_out"),
    [("true", True, False), ("false", False, False), ("sleep 5", False, True)],
)
def test_the_after_land_hook_is_timed_as_its_own_part_with_its_exit_and_timeout(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    ok: bool,
    timed_out: bool,
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    claims.config.repos["api"] = RepoConfig(push=True, gates={"main": TRUE}, after_merge=hook)
    monkeypatch.setattr(claims, "is_container", lambda _node: True)
    monkeypatch.setattr(claims, "note", lambda *args, **kwargs: None)
    monkeypatch.setattr(push_module, "AFTER_MERGE_TIMEOUT_SECONDS", 0.3)

    landing._after_merge(job, claims.root / "api")

    (kept,) = job.phases[0].parts
    assert (kept.name, kept.ok, kept.timed_out) == ("after_merge", ok, timed_out)


def test_a_sweep_that_expires_a_running_landing_closes_its_phase_and_ends_it(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, _ = clock_estate
    job = base_job(claims, landing)
    assert claims.jobs.update(job)

    assert expire_jobs(claims.ops, claims.jobs, "T1") == 1

    read = claims.jobs.get(job.id)
    assert read is not None
    assert (read.state, read.phases[0].outcome) == (JobState.EXPIRED, "expired")
    assert read.ended_at is not None and read.phases[0].ended_at is not None


def test_the_clocks_a_landing_is_given_are_the_ones_its_record_reads(
    clock_estate: tuple[Claims, MergeJobs, Ticking],
) -> None:
    claims, landing, ticking = clock_estate
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)

    job = landing._new_job(JobKind.MERGE, "T1", "api", "main", {})

    assert job.started_at == at(1)
    assert ticking.wall == 1
