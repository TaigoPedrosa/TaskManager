import json
import os
import sqlite3
import threading
import time as real_time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from lifecycle_estate import add, make_estate, on_branch, push_main, unsynced  # noqa: F401
from support.owned import job_tok
from support.repos import git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import Job, JobPhase, NodeVerification
from taskmanager.core.status import JobKind, JobState, Outcome, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing
from taskmanager.engine.landing import jobs as jobs_module

pytestmark = pytest.mark.usefixtures("unsynced")

T0 = datetime(2026, 1, 1, tzinfo=UTC)
PATTERN = r"^(FAIL \S+)$"
GREEN = Gate(failing_pattern=PATTERN, command="true", timeout=60)
RED_WITH_FEATURE = Gate(
    failing_pattern=PATTERN,
    command='test ! -e "{worktree}/feature.py" || { echo "FAIL t1"; exit 1; }',
    timeout=60,
)
STEP = 10.0
runner = CliRunner()


class FakeTime:
    """A wall clock that moves only when a test moves it, and a monotonic clock that moves `tick`
    seconds on each read, so a timed part's seconds are the number of reads it made."""

    def __init__(self) -> None:
        self.wall = 0.0
        self.mono = 0.0
        self.tick = 0.5
        self._guard = threading.Lock()

    def now(self) -> datetime:
        with self._guard:
            return T0 + timedelta(seconds=self.wall)

    def advance(self, seconds: float) -> None:
        with self._guard:
            self.wall += seconds

    def monotonic(self) -> float:
        with self._guard:
            self.mono += self.tick
            return self.mono

    def sleep(self, seconds: float) -> None:
        with self._guard:
            self.mono += seconds


def estate_with(tmp_path: Path, gate: Gate) -> tuple[Claims, Landing, FakeTime]:
    config = ProjectConfig(repos={"api": RepoConfig(push=True, gates={"main": gate})})
    claims = make_estate(tmp_path, config=config)
    fake = FakeTime()
    landing = Landing(
        claims.root,
        claims.config,
        claims,
        CacheRepository(claims.nodes.db),
        claims.jobs,
        detach=False,
        sleep=fake.sleep,
        clock=fake.now,
        monotonic=fake.monotonic,
    )
    return claims, landing, fake


def reviewed(claims: Claims, node_id: str = "T1", content: str = "x = 1\n") -> None:
    add(claims, node_id, status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", f"tm/{node_id}", "feature.py", content)
    claims.nodes.add_verification(
        NodeVerification(
            node_id=node_id,
            verification_type=VerificationType.FILE_EXISTS,
            target_path="api/feature.py",
        )
    )


def claimed(claims: Claims, node_id: str = "T1") -> str:
    started = claims.start(node_id, "merger", "s1")
    assert started.job is not None, started.reason
    return started.job


def stored(claims: Claims, job_id: str) -> Job:
    job = claims.jobs.get(job_id)
    assert job is not None
    return job


def each_step_takes(landing: Landing, fake: FakeTime, seconds: float = STEP) -> None:
    """Every step the runner runs starts after `seconds` of wall time, so each phase has a length
    and no two instants of the record coincide except where one phase ends as the next opens."""
    for name in ("_build", "_gate", "_push", "_verify"):
        original = getattr(landing, name)

        def timed(job: Job, original: Callable[[Job], object] = original) -> object:
            fake.advance(seconds)
            return original(job)

        setattr(landing, name, timed)


def test_a_green_landing_records_phases_that_chain_and_parts_timed_by_the_fake_clock(
    tmp_path: Path,
) -> None:
    claims, landing, fake = estate_with(tmp_path, GREEN)
    reviewed(claims)
    each_step_takes(landing, fake)
    job_id = claimed(claims)

    assert landing.run(job_id) == JobState.SUCCEEDED

    job = stored(claims, job_id)
    assert job.started_at == job.phases[0].started_at == T0
    assert [(p.step, p.outcome) for p in job.phases] == [
        ("start", "gate"),
        ("gate", "push"),
        ("push", "verify"),
        ("verify", "succeeded"),
    ]
    assert [p.started_at for p in job.phases[1:]] == [p.ended_at for p in job.phases[:-1]]
    assert job.ended_at == job.phases[-1].ended_at == T0 + timedelta(seconds=4 * STEP)
    timed = {q.name: q for p in job.phases for q in p.parts}
    assert (timed["gate_tip"].seconds, timed["verify"].seconds) == (0.5, 0.5)
    assert job.active_seconds(fake.now()) == 4 * STEP
    assert job.gate_seconds() == 0.5
    with closing(sqlite3.connect(claims.root / ".taskmanager" / "state.db")) as db:
        ran_by = db.execute(
            "SELECT DISTINCT ran_by FROM verification_results WHERE node_id = 'T1' "
            "AND ran_by != 'migration'"
        ).fetchall()
    assert ran_by == [(job_id,)]


def test_a_red_tip_over_a_green_base_ends_own_defect_with_its_end(tmp_path: Path) -> None:
    claims, landing, fake = estate_with(tmp_path, RED_WITH_FEATURE)
    reviewed(claims)
    each_step_takes(landing, fake)
    job_id = claimed(claims)

    assert landing.run(job_id) == JobState.OWN_DEFECT

    job = stored(claims, job_id)
    assert job.state == JobState.OWN_DEFECT
    assert job.ended_at == job.phases[-1].ended_at is not None
    assert job.phases[-1].outcome == "own_defect"
    parts = [(q.name, q.ok) for p in job.phases for q in p.parts]
    assert ("gate_tip", False) in parts and ("gate_base", True) in parts


def test_a_conflict_parks_the_landing_and_a_resume_appends_phases_after_the_gap(
    tmp_path: Path,
) -> None:
    claims, landing, fake = estate_with(tmp_path, GREEN)
    reviewed(claims)
    push_main(claims.root / "api", "feature.py", "x = 2\n")
    each_step_takes(landing, fake)
    job_id = claimed(claims)

    assert landing.run(job_id) == JobState.NEEDS_AGENT

    parked = stored(claims, job_id)
    assert parked.ended_at is None
    assert parked.phases[-1].outcome == "needs_agent"
    before = len(parked.phases)
    worktree = Path(parked.worktree or "")
    (worktree / "feature.py").write_text("x = 3\n")
    git(worktree, "add", "feature.py")
    git(worktree, "commit", "-q", "--no-edit")
    claims.start("T1", "agent", "s2")
    fake.advance(100)

    assert landing.resume(job_id, token=job_tok(landing, job_id)) == JobState.SUCCEEDED

    job = stored(claims, job_id)
    assert len(job.phases) > before
    gap = (job.phases[before].started_at - job.phases[before - 1].ended_at).total_seconds()  # type: ignore[operator]
    assert gap >= 100
    assert job.parked_seconds(fake.now()) == gap
    assert job.active_seconds(fake.now()) == sum(
        (p.ended_at - p.started_at).total_seconds()
        for p in job.phases  # type: ignore[operator]
    )
    assert job.active_seconds(fake.now()) < gap


def test_a_gate_held_on_a_fifo_and_killed_by_a_release_closes_at_the_beaten_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fifo = tmp_path / "hold"
    os.mkfifo(fifo)
    claims, landing, fake = estate_with(
        tmp_path, Gate(failing_pattern=PATTERN, command=f"cat '{fifo}' > /dev/null", timeout=60)
    )
    reviewed(claims)
    monkeypatch.setattr(jobs_module, "HEARTBEAT_SECONDS", 0.01)
    job_id = claimed(claims)
    runs = threading.Thread(target=landing.run, args=(job_id,), daemon=True)
    runs.start()

    def wait_for(done: Callable[[], bool], what: str) -> None:
        for _ in range(1000):
            if done():
                return
            real_time.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what}")

    def open_part() -> bool:
        phases = stored(claims, job_id).phases
        return bool(phases) and any(q.name == "gate_tip" for q in phases[-1].parts)

    wait_for(open_part, "the gate_tip part to open")
    fake.advance(5)
    wait_for(lambda: stored(claims, job_id).heartbeat >= T0 + timedelta(seconds=5), "a beat")
    beaten = stored(claims, job_id).heartbeat

    claims.release("T1", agent="merger", token=job_tok(landing, job_id))

    released = stored(claims, job_id)
    assert released.state == JobState.EXPIRED
    closed = released.phases[-1]
    assert (closed.ended_at, closed.outcome) == (beaten, "expired")
    (tip,) = [q for q in closed.parts if q.name == "gate_tip"]
    assert tip.seconds == round((beaten - tip.started_at).total_seconds(), 1)
    fd = None
    for _ in range(1000):
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError:
            real_time.sleep(0.01)
    if fd is not None:
        os.close(fd)
    runs.join(timeout=30)
    assert not runs.is_alive()


def pushing_job(claims: Claims, landing: Landing) -> Job:
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    job = landing._new_job(JobKind.LAND, "T1", "api", "main", {})
    job.phases.append(JobPhase(step="push", started_at=landing.clock()))
    assert claims.jobs.update(job)
    return job


def test_a_branch_lock_held_by_another_job_and_released_after_two_seconds_is_a_two_second_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, fake = estate_with(tmp_path, GREEN)
    job = pushing_job(claims, landing)
    other = claims.jobs.create(Job(kind=JobKind.LAND, node_id="T1", repo="api", target="main"))
    assert claims.jobs.acquire_branch("api", "main", other.id)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        fake.sleep(seconds)
        if len(sleeps) == 2:
            claims.jobs.release_branch("api", "main", other.id)

    monkeypatch.setattr(jobs_module, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=sleep))
    monkeypatch.setattr(landing, "_squash", lambda *_args, **_kwargs: JobState.NEEDS_AGENT)
    fake.tick = 0.0

    assert landing._move_branch(job, claims.root / "api", "done") == JobState.NEEDS_AGENT

    (wait,) = stored(claims, job.id).phases[0].parts
    assert (wait.name, wait.lock, wait.ok) == ("lock_wait", "branch", True)
    assert wait.seconds == 2.0
    assert sleeps == [1, 1]
    assert stored(claims, job.id).lock_seconds() == wait.seconds


def test_a_second_landing_on_the_same_base_reads_the_baseline_the_first_stored_as_cached(
    tmp_path: Path,
) -> None:
    claims, landing, _ = estate_with(tmp_path, RED_WITH_FEATURE)
    reviewed(claims, "T1")
    reviewed(claims, "T2", "x = 2\n")
    first, second = claimed(claims, "T1"), claimed(claims, "T2")

    assert landing.run(first) == JobState.OWN_DEFECT
    assert landing.run(second) == JobState.OWN_DEFECT

    def served(job_id: str) -> list[str | None]:
        return [
            q.served
            for p in stored(claims, job_id).phases
            for q in p.parts
            if q.name == "gate_base"
        ]

    assert served(first) == ["ran"]
    assert served(second) == ["cached"]


def test_a_baseline_another_landing_stores_while_this_one_waits_is_served_as_waited(
    tmp_path: Path,
) -> None:
    claims, landing, fake = estate_with(tmp_path, GREEN)
    job = pushing_job(claims, landing)
    api = claims.root / "api"
    job.worktree = str(api)
    sha = gitops.rev_parse(api, "HEAD")
    job.result["base_sha"] = sha
    key = gates.baseline_key(GREEN, gitops.cone_of(api))
    other = claims.jobs.create(Job(kind=JobKind.LAND, node_id="T1", repo="api", target="main"))
    assert claims.jobs.acquire_branch("api", f"baseline/{sha}/{key}", other.id)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        fake.sleep(seconds)
        if len(sleeps) == 2:
            landing.cache.put_baseline("api", sha, key, gates.GateRun(0, None, "ok"))

    landing.sleep = sleep
    fake.tick = 0.0

    landing._baseline(job, GREEN)

    (kept,) = job.phases[0].parts
    assert (kept.name, kept.served, kept.ok) == ("gate_base", "waited", True)
    assert kept.seconds == 2.0
    assert sleeps == [1, 1]


def test_the_job_commands_and_task_get_print_a_landings_times(tmp_path: Path) -> None:
    claims, landing, fake = estate_with(tmp_path, GREEN)
    reviewed(claims)
    each_step_takes(landing, fake)
    job_id = claimed(claims)
    assert landing.run(job_id) == JobState.SUCCEEDED

    def tm(*args: str) -> str:
        res = runner.invoke(app, [*args, "--path", str(claims.root)], terminal_width=400)
        assert res.exit_code == 0, res.output
        return res.stdout

    status = json.loads(tm("job", "status", job_id))
    listed = next(j for j in json.loads(tm("job", "list", "--json")) if j["id"] == job_id)
    on_task = next(
        j for j in json.loads(tm("task", "get", "T1", "--json"))["jobs"] if j["id"] == job_id
    )
    for doc in (status, listed, on_task):
        assert doc["started_at"] == "2026-01-01T00:00:00Z"
        assert doc["ended_at"] == "2026-01-01T00:00:40Z"
        assert (doc["phases"][0]["step"], doc["phases"][0]["outcome"]) == ("start", "gate")
        assert [q["name"] for q in doc["phases"][1]["parts"]] == ["verify", "gate_tip"]
    table = tm("job", "list")
    header = next(line for line in table.splitlines() if "Job ID" in line)
    columns = [c.strip() for c in header.split("┃")[1:-1]]
    row = next(line for line in table.splitlines() if job_id in line)
    cells = dict(zip(columns, [c.strip() for c in row.split("│")[1:-1]], strict=True))
    assert (cells["Active"], cells["Gate"], cells["Lock"]) == ("40s", "0s", "")
