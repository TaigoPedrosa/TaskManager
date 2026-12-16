import json
import uuid
from collections.abc import Collection
from datetime import datetime
from typing import Any

from taskmanager.core.models import Job, JobPhase
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp

_COLUMNS = (
    "id, kind, node_id, repo, target, state, step, worktree, pid, heartbeat, result_json, "
    "started_at, ended_at, phases_json"
)
_LIVE = (JobState.RUNNING, JobState.NEEDS_AGENT)
# The `result` key a restored landing carries, so a fold never takes it for a landing of this
# estate.
RESTORED = "restored"


def _row_to_job(row: tuple[Any, ...]) -> Job:
    return Job(
        id=row[0],
        kind=JobKind(row[1]),
        node_id=row[2],
        repo=row[3],
        target=row[4],
        state=JobState(row[5]),
        step=row[6],
        worktree=row[7],
        pid=row[8],
        heartbeat=parse_db_datetime(row[9]),
        result=json.loads(row[10]),
        started_at=_read_time(row[11]),
        ended_at=_read_time(row[12]),
        phases=[JobPhase.model_validate(p) for p in json.loads(row[13])],
    )


def _read_time(stored: str | None) -> datetime | None:
    return None if stored is None else parse_db_datetime(stored)


def _write_time(at: datetime | None) -> str | None:
    # `to_db_timestamp(None)` is now, which a time the job never had must not become.
    return None if at is None else to_db_timestamp(at)


class JobRepository:
    """Landing, sync and command jobs, and the branch locks a landing's compare-and-swap runs
    under. Both live in `state.db`, so a job row and the node status it moves commit together."""

    def __init__(self, db_mgr: DatabaseManager) -> None:
        self.db = db_mgr

    def create(self, job: Job) -> Job:
        created = job.model_copy(update={"id": job.id or f"{job.kind}-{uuid.uuid4().hex[:12]}"})
        with self.db.get_state_connection() as conn:
            conn.execute(
                f"INSERT INTO jobs ({_COLUMNS}) VALUES ({', '.join('?' * 14)})",
                (
                    created.id,
                    created.kind.value,
                    created.node_id,
                    created.repo,
                    created.target,
                    created.state.value,
                    created.step,
                    created.worktree,
                    created.pid,
                    to_db_timestamp(created.heartbeat),
                    json.dumps(created.result),
                    *self._times(created),
                ),
            )
            self.db.spec_commit(conn)
        return created

    def get(self, job_id: str) -> Job | None:
        with self.db.get_state_connection() as conn:
            row = conn.execute(f"SELECT {_COLUMNS} FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    def for_node(self, node_id: str) -> list[Job]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM jobs WHERE node_id = ? ORDER BY rowid ASC", (node_id,)
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def succeeded_land_jobs(self, node_id: str, repo: str) -> list[Job]:
        """The node's landing jobs in `repo` that succeeded, oldest first."""
        return [
            j
            for j in self.for_node(node_id)
            if j.kind == JobKind.MERGE
            and j.repo == repo
            and j.state == JobState.SUCCEEDED
            and not j.result.get(RESTORED)
        ]

    def list_jobs(
        self, node_id: str | None = None, states: Collection[JobState] | None = None
    ) -> list[Job]:
        where: list[str] = []
        params: list[str] = []
        if node_id is not None:
            where.append("node_id = ?")
            params.append(node_id)
        if states is not None:
            where.append(f"state IN ({', '.join('?' for _ in states)})")
            params.extend(s.value for s in states)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM jobs{clause} ORDER BY rowid ASC", params
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def update(self, job: Job) -> bool:
        """Writes a live job's progress (step, worktree, pid, heartbeat, result, times, phases),
        never its state: a job expired under its running process stays expired and records
        nothing more. A heartbeat never moves back. False when the job is missing or no longer
        live."""
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE jobs SET step = ?, worktree = ?, pid = ?, heartbeat = MAX(heartbeat, ?),
                    result_json = ?, started_at = ?, ended_at = ?, phases_json = ?
                WHERE id = ? AND state IN (?, ?)
                """,
                (*self._progress(job), job.id, *(s.value for s in _LIVE)),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def set_state(self, job: Job, expected: Collection[JobState] | None = None) -> bool:
        """Writes `job` whole, its state included, only while the stored state is one of
        `expected` (any state when None): the one write that moves a job's state, so two writers
        racing to end a job cannot both win. False when nothing was written."""
        allowed = list(expected) if expected is not None else list(JobState)
        placeholders = ", ".join("?" for _ in allowed)
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                f"""
                UPDATE jobs SET state = ?, step = ?, worktree = ?, pid = ?,
                    heartbeat = MAX(heartbeat, ?), result_json = ?, started_at = ?, ended_at = ?,
                    phases_json = ?
                WHERE id = ? AND state IN ({placeholders})
                """,
                (job.state.value, *self._progress(job), job.id, *(s.value for s in allowed)),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    @staticmethod
    def _progress(job: Job) -> tuple[object, ...]:
        return (
            job.step,
            job.worktree,
            job.pid,
            to_db_timestamp(job.heartbeat),
            json.dumps(job.result),
            *JobRepository._times(job),
        )

    @staticmethod
    def _times(job: Job) -> tuple[str | None, str | None, str]:
        return (
            _write_time(job.started_at),
            _write_time(job.ended_at),
            json.dumps([p.model_dump(mode="json") for p in job.phases]),
        )

    def beat(self, job_id: str, at: datetime) -> bool:
        """Moves a running job's heartbeat forward to `at`; a parked or ended job keeps its own."""
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET heartbeat = MAX(heartbeat, ?) WHERE id = ? AND state = ?",
                (to_db_timestamp(at), job_id, JobState.RUNNING.value),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def expire(self, job_id: str, at: datetime) -> bool:
        """Ends a live job as `expired`. A part and a phase still open close at the job's last
        heartbeat, the last sign of life, or at the start of their latest part when that opened
        after it (a heartbeat beats every 30 s, a part opens between beats), and a landing's
        `ended_at` is `at`. False when the job
        is missing or already ended."""
        with self.db.spec_transaction():
            job = self.get(job_id)
            if job is None or job.state not in _LIVE:
                return False
            for phase in job.phases:
                if phase.ended_at is not None:
                    continue
                phase.ended_at = max(
                    job.heartbeat, phase.started_at, *(q.started_at for q in phase.parts)
                )
                phase.outcome = JobState.EXPIRED.value
                for part in phase.parts:
                    if part.seconds is None:
                        part.seconds = round((phase.ended_at - part.started_at).total_seconds(), 1)
            if job.kind == JobKind.MERGE:
                job.ended_at = at
            job.state = JobState.EXPIRED
            return self.set_state(job, _LIVE)

    def restore(self, job: Job) -> None:
        """Writes an exported landing back whole, its times as they were, marked `restored`: it
        has no step, worktree or process, and no landing folds it in."""
        with self.db.get_state_connection() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO jobs ({_COLUMNS}) VALUES ({', '.join('?' * 14)})",
                (
                    job.id,
                    job.kind.value,
                    job.node_id,
                    job.repo,
                    job.target,
                    job.state.value,
                    None,
                    None,
                    None,
                    to_db_timestamp(job.heartbeat),
                    json.dumps({RESTORED: True}),
                    *self._times(job),
                ),
            )
            self.db.spec_commit(conn)

    def waiting_for_agent(self) -> list[Job]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM jobs WHERE state = ? ORDER BY rowid ASC",
                (JobState.NEEDS_AGENT.value,),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def acquire_branch(self, repo: str, branch: str, holder: str) -> bool:
        """Take `branch`'s lock for the job `holder`. A lock held by a job that is no longer
        running is stale, since only a running job moves a branch, and is taken over."""
        with self.db.get_state_connection() as conn:
            conn.execute(
                "DELETE FROM branch_locks WHERE repo = ? AND branch = ? AND holder <> ? "
                "AND holder NOT IN (SELECT id FROM jobs WHERE state = ?)",
                (repo, branch, holder, JobState.RUNNING.value),
            )
            conn.execute(
                "INSERT INTO branch_locks (repo, branch, holder, heartbeat) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(repo, branch) DO UPDATE SET heartbeat = excluded.heartbeat"
                " WHERE branch_locks.holder = excluded.holder",
                (repo, branch, holder, to_db_timestamp(None)),
            )
            (held_by,) = conn.execute(
                "SELECT holder FROM branch_locks WHERE repo = ? AND branch = ?", (repo, branch)
            ).fetchone()
            self.db.spec_commit(conn)
            return bool(held_by == holder)

    def release_branch(self, repo: str, branch: str, holder: str) -> None:
        with self.db.get_state_connection() as conn:
            conn.execute(
                "DELETE FROM branch_locks WHERE repo = ? AND branch = ? AND holder = ?",
                (repo, branch, holder),
            )
            self.db.spec_commit(conn)
