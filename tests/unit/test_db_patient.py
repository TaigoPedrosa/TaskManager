import logging
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate, unsynced  # noqa: F401
from support.closing import closed_with_test
from support.leases import take_lease

from taskmanager.core.models import GateRun, Job, Lease, LedgerEvent
from taskmanager.core.status import JobKind, JobState
from taskmanager.db import connection
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import (
    PATIENT_PAUSE,
    PATIENT_TRY,
    DatabaseManager,
    PatienceEnded,
    patient,
    stop_waiting,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.config import ConfigStore

pytestmark = pytest.mark.usefixtures("unsynced")


@pytest.fixture(autouse=True)
def fresh_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_STOP", threading.Event())
    monkeypatch.setattr(connection, "PATIENT_TRY", 0)


class Holder:
    """A second connection holding the write lock of one database file until released."""

    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("BEGIN IMMEDIATE")
        self.held = True

    def release(self) -> None:
        if self.held:
            self.conn.execute("COMMIT")
            self.held = False

    def close(self) -> None:
        self.release()
        self.conn.close()


class Pauses:
    def __init__(self, holder: Holder, release_on: int = 1) -> None:
        self.holder = holder
        self.release_on = release_on
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if len(self.calls) >= self.release_on:
            self.holder.release()


@pytest.fixture
def estate(tmp_path: Path) -> Iterator[DatabaseManager]:
    claims = make_estate(tmp_path)
    add(claims, "T1")
    db = claims.nodes.db
    JobRepository(db).create(
        Job(id="j1", kind=JobKind.MERGE, node_id="T1", repo="api", target="main", step="a")
    )
    take_lease(
        RuntimeRepository(db),
        Lease(task_id="T1", agent_id="a", session_id="s", branch_name="tm/T1", token="t"),
        [],
    )
    yield db
    db.close()


def holder_for(db: DatabaseManager, name: str) -> Holder:
    return Holder(db.taskmanager_dir / name)


def job_step(db: DatabaseManager) -> str:
    job = JobRepository(db).get("j1")
    assert job is not None
    return job.step


def test_a_job_update_lands_after_the_holder_commits_on_the_first_pause(
    estate: DatabaseManager,
) -> None:
    jobs = JobRepository(estate)
    job = jobs.get("j1")
    assert job is not None
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses):
        assert jobs.update(job.model_copy(update={"step": "b"}))

    assert pauses.calls == [PATIENT_PAUSE]
    assert job_step(estate) == "b"
    holder.close()


def test_a_job_state_change_lands_after_the_holder_commits(estate: DatabaseManager) -> None:
    jobs = JobRepository(estate)
    job = jobs.get("j1")
    assert job is not None
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses):
        assert jobs.set_state(job.model_copy(update={"state": JobState.SUCCEEDED}))

    assert pauses.calls == [PATIENT_PAUSE]
    stored = jobs.get("j1")
    assert stored is not None and stored.state == JobState.SUCCEEDED
    holder.close()


def test_a_heartbeat_lands_after_the_holder_commits(estate: DatabaseManager) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses):
        assert RuntimeRepository(estate).heartbeat("T1")

    assert pauses.calls == [PATIENT_PAUSE]
    holder.close()


def test_a_spec_transaction_begins_and_commits_after_the_holder_commits(
    estate: DatabaseManager,
) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses), estate.spec_transaction() as conn:
        conn.execute("UPDATE jobs SET step = 'tx' WHERE id = 'j1'")

    assert pauses.calls == [PATIENT_PAUSE]
    assert job_step(estate) == "tx"
    holder.close()


def test_executemany_replays_a_one_shot_iterator_whole(estate: DatabaseManager) -> None:
    with estate.get_state_connection() as conn:
        conn.execute("CREATE TABLE bulk (n INTEGER)")
        conn.commit()
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses), estate.get_state_connection() as conn:
        conn.executemany("INSERT INTO bulk VALUES (?)", iter([(1,), (2,), (3,)]))
        conn.commit()

    with estate.get_state_connection() as conn:
        assert conn.execute("SELECT n FROM bulk ORDER BY n").fetchall() == [(1,), (2,), (3,)]
    assert pauses.calls == [PATIENT_PAUSE]
    holder.close()


def test_a_ledger_insert_lands_on_the_audit_database_after_the_holder_commits(
    estate: DatabaseManager,
) -> None:
    holder = holder_for(estate, "audit.db")
    pauses = Pauses(holder)

    with patient(lambda: True, pauses):
        LedgerRepository(estate).append(LedgerEvent(actor_id="a", command="x.y", target_id="T1"))

    audit = sqlite3.connect(estate.ledger_db)
    assert audit.execute("SELECT command FROM ledger_events").fetchall() == [("x.y",)]
    audit.close()
    assert pauses.calls == [PATIENT_PAUSE]
    holder.close()


def test_a_gate_run_lands_on_the_cache_database_after_the_holder_commits(
    estate: DatabaseManager,
) -> None:
    holder = holder_for(estate, "cache.db")
    pauses = Pauses(holder)
    run = GateRun(0, frozenset(), "", seconds=1.0, cases=())

    with patient(lambda: True, pauses):
        CacheRepository(estate).put_gate_run("api", "t1", "h", "tip", run, [])

    cache = sqlite3.connect(estate.cache_db)
    assert cache.execute("SELECT repo FROM gate_runs").fetchall() == [("api",)]
    cache.close()
    assert pauses.calls == [PATIENT_PAUSE]
    holder.close()


def test_a_thread_that_is_not_patient_fails_busy_at_once(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1")
    root = claims.nodes.db.dir.parent
    ConfigStore(root).set("db.busy_timeout", "0")
    db = DatabaseManager(root / ".taskmanager")
    JobRepository(db).create(Job(id="j1", kind=JobKind.MERGE, node_id="T1", repo="api", target="m"))
    job = JobRepository(db).get("j1")
    assert job is not None
    run = GateRun(0, frozenset(), "", seconds=1.0, cases=())

    state = holder_for(db, "state.db")
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        JobRepository(db).update(job)
    state.close()
    cache = holder_for(db, "cache.db")
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        CacheRepository(db).put_gate_run("api", "t1", "h", "tip", run, [])
    cache.close()
    db.close()


def test_another_thread_is_not_patient_because_this_one_is(estate: DatabaseManager) -> None:
    ConfigStore(estate.taskmanager_dir.parent).set("db.busy_timeout", "0")
    jobs = JobRepository(closed_with_test(DatabaseManager(estate.taskmanager_dir)))
    job = jobs.get("j1")
    assert job is not None
    holder = holder_for(estate, "state.db")
    calls: list[str] = []
    outcome: list[BaseException] = []

    def other() -> None:
        try:
            jobs.update(job)
        except sqlite3.OperationalError as exc:
            outcome.append(exc)

    def keep() -> bool:
        calls.append("keep")
        return True

    def pause(_: float) -> None:
        calls.append("pause")

    with patient(keep, pause):
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert len(outcome) == 1 and "database is locked" in str(outcome[0])
    assert calls == []
    holder.close()


def test_a_write_that_fails_busy_inside_an_open_transaction_is_not_retried(
    estate: DatabaseManager,
) -> None:
    calls: list[str] = []
    holder = None
    with estate.get_state_connection() as conn:
        conn.execute("BEGIN")
        conn.execute("SELECT count(*) FROM jobs").fetchone()
        holder = holder_for(estate, "state.db")
        with (
            patient(lambda: calls.append("keep") or True, lambda _: calls.append("pause")),
            pytest.raises(sqlite3.OperationalError),
        ):
            conn.execute("UPDATE jobs SET step = 'x' WHERE id = 'j1'")
        conn.rollback()
    holder.close()
    assert calls == []


def test_a_wait_no_longer_wanted_raises_patience_ended_and_sets_the_stop(
    estate: DatabaseManager,
) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder, release_on=99)

    with patient(lambda: False, pauses), pytest.raises(PatienceEnded) as ended:
        RuntimeRepository(estate).heartbeat("T1")

    assert isinstance(ended.value.__cause__, sqlite3.OperationalError)
    assert pauses.calls == []
    assert connection._STOP.is_set()
    holder.close()


def test_after_the_stop_a_busy_write_fails_at_once_with_no_wait(
    estate: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection, "PATIENT_TRY", PATIENT_TRY)
    holder = holder_for(estate, "state.db")
    calls: list[str] = []

    with patient(lambda: calls.append("keep") or True, lambda _: calls.append("pause")):
        stop_waiting()
        with pytest.raises(PatienceEnded) as ended:
            RuntimeRepository(estate).heartbeat("T1")
        assert isinstance(ended.value.__cause__, sqlite3.OperationalError)
        with estate.get_ledger_connection() as conn:
            conn.execute("PRAGMA busy_timeout").fetchone()
        with estate.get_state_connection() as conn:
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 0

    assert calls == []
    holder.close()


def test_the_per_try_wait_holds_inside_patience_and_the_configured_one_outside(
    estate: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection, "PATIENT_TRY", PATIENT_TRY)

    def wait(db: DatabaseManager) -> int:
        with db.get_state_connection() as conn:
            return int(conn.execute("PRAGMA busy_timeout").fetchone()[0])

    before = wait(estate)
    with patient(lambda: True):
        assert wait(estate) == PATIENT_TRY * 1000
        inside = DatabaseManager(estate.taskmanager_dir)
        assert wait(inside) == PATIENT_TRY * 1000
    assert wait(estate) == estate.busy_timeout * 1000 == before
    assert wait(inside) == inside.busy_timeout * 1000
    inside.close()


def test_a_nested_patience_governs_until_it_exits(estate: DatabaseManager) -> None:
    holder = holder_for(estate, "state.db")
    calls: list[str] = []

    def outer_pause(_: float) -> None:
        calls.append("outer")
        holder.release()

    def inner_pause(_: float) -> None:
        calls.append("inner")
        holder.release()

    with patient(lambda: calls.append("outer-keep") or True, outer_pause):
        with patient(lambda: calls.append("inner-keep") or True, inner_pause):
            RuntimeRepository(estate).heartbeat("T1")
        holder.conn.execute("BEGIN IMMEDIATE")
        holder.held = True
        RuntimeRepository(estate).heartbeat("T1")

    assert calls == ["inner-keep", "inner", "outer-keep", "outer"]
    holder.close()


def test_a_wait_check_that_is_itself_refused_busy_counts_as_wanted(
    estate: DatabaseManager,
) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)

    keep_error = sqlite3.OperationalError("database is locked")
    keep_error.sqlite_errorcode = sqlite3.SQLITE_BUSY

    def busy() -> bool:
        raise keep_error

    with patient(busy, pauses):
        assert RuntimeRepository(estate).heartbeat("T1")

    assert pauses.calls == [PATIENT_PAUSE]
    holder.close()


def test_a_wait_check_that_fails_otherwise_raises_its_own_error(estate: DatabaseManager) -> None:
    holder = holder_for(estate, "state.db")

    def broken() -> bool:
        raise sqlite3.OperationalError("no such table: nodes")

    with patient(broken, lambda _: None), pytest.raises(sqlite3.OperationalError, match="no such"):
        RuntimeRepository(estate).heartbeat("T1")
    holder.close()


def test_a_refused_statement_logs_the_wait_once_across_its_tries(
    estate: DatabaseManager, caplog: pytest.LogCaptureFixture
) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder, release_on=3)

    with (
        caplog.at_level(logging.WARNING, logger="taskmanager.db.connection"),
        patient(lambda: True, pauses),
    ):
        RuntimeRepository(estate).heartbeat("T1")

    lines = [r for r in caplog.records if r.name == "taskmanager.db.connection"]
    assert [r.getMessage() for r in lines] == ["waiting for the write lock on state.db"]
    assert lines[0].levelno == logging.WARNING
    assert len(pauses.calls) == 3
    holder.close()


def test_a_wait_check_runs_with_patience_suspended(estate: DatabaseManager) -> None:
    holder = holder_for(estate, "state.db")
    pauses = Pauses(holder)
    seen: list[int] = []

    def keep() -> bool:
        with pytest.raises(sqlite3.OperationalError):
            estate.get_state_connection().__enter__().execute(
                "UPDATE jobs SET step = 'k' WHERE id = 'j1'"
            )
        seen.append(len(pauses.calls))
        return True

    with patient(keep, pauses):
        RuntimeRepository(estate).heartbeat("T1")

    assert seen == [0]
    holder.close()
