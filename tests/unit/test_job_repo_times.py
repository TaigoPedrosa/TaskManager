from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lifecycle_estate import make_estate, unsynced  # noqa: F401

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job, JobPhase, Node, PhasePart
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine.claims import Claims

pytestmark = pytest.mark.usefixtures("unsynced")

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def claims(tmp_path: Path) -> Claims:
    claims = make_estate(tmp_path)
    claims.nodes.save_node(Node(id="N", kind=NodeKind.TASK, title="N"))
    return claims


@pytest.fixture
def jobs(claims: Claims) -> JobRepository:
    return JobRepository(claims.nodes.db)


def land(state: JobState = JobState.RUNNING, **fields: object) -> Job:
    return Job(
        kind=JobKind.MERGE,
        node_id="N",
        repo=".",
        target="main",
        state=state,
        heartbeat=at(30),
        started_at=at(0),
        **fields,  # type: ignore[arg-type]
    )


def open_phase() -> JobPhase:
    return JobPhase(
        step="gate",
        started_at=at(10),
        parts=[PhasePart(name="gate_tip", started_at=at(12))],
    )


def read(jobs: JobRepository, job_id: str) -> Job:
    found = jobs.get(job_id)
    assert found is not None
    return found


def test_creating_a_sync_job_writes_no_time(jobs: JobRepository) -> None:
    created = jobs.create(Job(kind=JobKind.SYNC, node_id="N", repo=".", target="main"))

    stored = read(jobs, created.id)
    assert (stored.started_at, stored.ended_at, stored.phases) == (None, None, [])
    with jobs.db.get_state_connection() as conn:
        raw = conn.execute(
            "SELECT started_at, ended_at, phases_json FROM jobs WHERE id = ?", (created.id,)
        ).fetchone()
    assert raw == (None, None, "[]")


def test_set_state_keeps_the_ended_at_the_job_carries(jobs: JobRepository) -> None:
    created = jobs.create(land())
    ended = created.model_copy(update={"state": JobState.SUCCEEDED, "ended_at": at(45)})

    assert jobs.set_state(ended, {JobState.RUNNING})
    assert jobs.set_state(ended, {JobState.SUCCEEDED})

    stored = read(jobs, created.id)
    assert (stored.state, stored.started_at, stored.ended_at) == (
        JobState.SUCCEEDED,
        at(0),
        at(45),
    )


def test_an_update_with_an_older_heartbeat_leaves_the_newer_stored_beat(
    jobs: JobRepository,
) -> None:
    created = jobs.create(land())
    assert jobs.beat(created.id, at(90))

    assert jobs.update(created.model_copy(update={"heartbeat": at(50)}))

    assert read(jobs, created.id).heartbeat == at(90)


def test_a_beat_moves_only_a_running_jobs_heartbeat(jobs: JobRepository) -> None:
    running = jobs.create(land())
    parked = jobs.create(land(JobState.NEEDS_AGENT))
    ended = jobs.create(land(JobState.SUCCEEDED))

    assert jobs.beat(running.id, at(99))
    assert not jobs.beat(parked.id, at(99))
    assert not jobs.beat(ended.id, at(99))

    assert read(jobs, running.id).heartbeat == at(99)
    assert read(jobs, parked.id).heartbeat == at(30)
    assert read(jobs, ended.id).heartbeat == at(30)


def test_expiring_a_landing_closes_its_open_part_and_phase_at_the_stored_heartbeat(
    jobs: JobRepository,
) -> None:
    created = jobs.create(land(phases=[open_phase()]))

    assert jobs.expire(created.id, at(500))

    stored = read(jobs, created.id)
    assert (stored.state, stored.ended_at) == (JobState.EXPIRED, at(500))
    phase = stored.phases[0]
    assert (phase.ended_at, phase.outcome) == (at(30), "expired")
    assert phase.parts[0].seconds == 18.0


def test_expiring_inside_a_node_transaction_joins_it_with_no_nested_begin(
    claims: Claims, jobs: JobRepository
) -> None:
    created = jobs.create(land(phases=[open_phase()]))

    with pytest.raises(RuntimeError, match="abort"), claims.nodes.transaction():
        assert jobs.expire(created.id, at(500))
        raise RuntimeError("abort")

    assert read(jobs, created.id).state == JobState.RUNNING

    with claims.nodes.transaction():
        assert jobs.expire(created.id, at(500))
    assert read(jobs, created.id).state == JobState.EXPIRED


def test_succeeded_land_jobs_leaves_out_a_restored_row_and_keeps_an_already_landed_one(
    jobs: JobRepository,
) -> None:
    landed = jobs.create(land(JobState.SUCCEEDED, ended_at=at(5), result={"already_landed": True}))
    restored = land(JobState.SUCCEEDED, ended_at=at(5)).model_copy(update={"id": "land-restored"})
    jobs.restore(restored)

    assert [j.id for j in jobs.succeeded_land_jobs("N", ".")] == [landed.id]
    assert read(jobs, "land-restored").result == {"restored": True}
