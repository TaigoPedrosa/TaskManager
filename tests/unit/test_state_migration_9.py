import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_state_migration import copy_of
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import (
    Condition,
    NodeSection,
    NodeVerification,
    Note,
)
from taskmanager.db import connection
from taskmanager.db.connection import DatabaseManager, StateSchemaTooOld
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import LEDGER_SCHEMA_SQL, STATE_MIGRATIONS, STATE_SCHEMA_VERSION
from taskmanager.engine.archive import ARCHIVE_FILE, archived_repo

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
_LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)
runner = CliRunner()


def _schema_8(db_file: Path, extra: str = "") -> None:
    """The file 0.3.0 wrote, carried through every migration up to schema 8."""
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        for version in range(2, 9):
            conn.executescript(STATE_MIGRATIONS[version])
        conn.executescript(extra)
        conn.execute("PRAGMA user_version = 8")
        conn.commit()
    finally:
        conn.close()


def _seed(db: DatabaseManager) -> None:
    """A row in each table through the repositories that write it in use."""
    with db.get_state_connection() as conn:
        # Today's node writer stores columns schema 8 does not have.
        for node_id in ("T1", "T2"):
            conn.execute(
                "INSERT INTO nodes (id, kind, title) VALUES (?, 'task', ?)",
                (node_id, f"task {node_id}"),
            )
        conn.commit()
    nodes = NodeRepository(db)
    nodes.save_section(
        NodeSection(node_id="T1", section_key="body", ordinal=1, header="## B", content="x")
    )
    with db.get_state_connection() as conn:
        # Schema 8's node_relations has no stage column, which the repository's insert names.
        conn.execute(
            "INSERT INTO node_relations (source_id, target_id, relation_type)"
            " VALUES ('T1', 'T2', 'depends_on')"
        )
        conn.commit()
    nodes.add_verification(
        NodeVerification(
            node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path="a.py"
        )
    )
    nodes.add_condition(Condition(node_id="T1", needs="ready", command="true"))
    # Schema 8's node_findings has none of the columns the repository's insert names since.
    # Schema 8 still keeps the checks table, which no repository writes any more.
    with db.get_state_connection() as conn:
        conn.execute(
            "INSERT INTO node_findings (node_id, number, source, severity, at, breaks)"
            " VALUES ('T1', 1, 'review', 'minor', 'a.py:1', 'b')"
        )
        conn.execute("INSERT INTO node_checks VALUES ('T1', 1, 'a.py:2', 'red', 't')")
        conn.commit()
    nodes.add_note(Note(node_id="T1", text="n"))
    jobs = JobRepository(db)
    # Schema 8's jobs has none of the time and phase columns the repository's insert names.
    with db.get_state_connection() as conn:
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat, result_json)"
            " VALUES ('land-1', 'land', 'T2', 'api', 'main', 'succeeded', ?, '{}')",
            (_LONG_AGO.isoformat(),),
        )
        conn.commit()
    assert jobs.acquire_branch("api", "main", "J")
    # Lapsed, since a live lease refuses the migration. Written as schema 8 stores it: the
    # repository's insert names the columns later schemas added.
    ago = _LONG_AGO.isoformat()
    with db.get_state_connection() as conn:
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, acquired_at,"
            " last_heartbeat, ttl_seconds, token) VALUES ('T1', 'a', 's', 'tm/T1', ?, ?, 1, 'tok')",
            (ago, ago),
        )
        conn.execute("INSERT INTO file_locks (file_path, task_id) VALUES ('api:a.py', 'T1')")
        conn.commit()


def _dump(db_file: Path) -> list[str]:
    conn = sqlite3.connect(db_file)
    try:
        return sorted(conn.iterdump())
    finally:
        conn.close()


def _reservations_sql(db_file: Path) -> str | None:
    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'reservations'").fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _schema_8_estate(root: Path, *, archive: bool = False) -> None:
    name = "schema-8-archive" if archive else "schema-8"
    copy_of(name, lambda tm_dir: _write_schema_8(tm_dir, archive=archive), root / ".taskmanager")


def _write_schema_8(tm_dir: Path, *, archive: bool) -> None:
    _schema_8(tm_dir / "state.db")
    if archive:
        _schema_8(tm_dir / ARCHIVE_FILE, LEDGER_SCHEMA_SQL)
    with pytest.MonkeyPatch.context() as at_8:
        at_8.setattr(connection, "STATE_SCHEMA_VERSION", 8)
        live = DatabaseManager(tm_dir)
        _seed(live)
        live.close()
        if archive:
            cold = DatabaseManager(tm_dir)
            cold.state_db = cold.ledger_db = tm_dir / ARCHIVE_FILE
            with cold.get_state_connection() as conn:
                conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('OLD', 'spec', 'old')")
                conn.commit()
            cold.close()


def test_migration_9_adds_reservations_as_tm_init_creates_them_and_leaves_every_row_unchanged(
    tmp_path: Path, estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _schema_8_estate(tmp_path)
    state_db = tmp_path / ".taskmanager" / "state.db"
    before = _dump(state_db)
    assert any(line.startswith('INSERT INTO "file_locks"') for line in before)
    assert _reservations_sql(state_db) is None

    monkeypatch.setattr(connection, "STATE_SCHEMA_VERSION", 9)
    db = DatabaseManager(tmp_path / ".taskmanager")
    assert db.migrate_state() == 8
    db.close()

    created = _reservations_sql(state_db)
    assert created is not None
    assert _dump(state_db) == sorted([*before, f"{created};"])
    conn = sqlite3.connect(state_db)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
    finally:
        conn.close()
    assert created == _reservations_sql(estate / ".taskmanager" / "state.db")


def test_tm_db_migrate_brings_a_schema_8_archive_to_schema_9_so_it_still_reads(
    tmp_path: Path,
) -> None:
    _schema_8_estate(tmp_path, archive=True)
    state_before = _dump(tmp_path / ".taskmanager" / "state.db")
    with pytest.raises(StateSchemaTooOld):
        archived_repo(tmp_path)

    result = runner.invoke(app, ["db", "migrate", "--path", str(tmp_path)])

    assert result.exit_code == 0, result.output
    backup = tmp_path / ".taskmanager" / "archive.db.schema8.bak"
    said = " ".join(result.output.split())
    assert (
        f"Migrated archive.db from schema 8 to {STATE_SCHEMA_VERSION}; the schema-8 copy is {backup}"
        in said
    )
    assert _dump(tmp_path / ".taskmanager" / "state.db.schema8.bak") == state_before
    assert [n.id for n in archived_repo(tmp_path).list_nodes()] == ["OLD"]
    again = runner.invoke(app, ["db", "migrate", "--path", str(tmp_path)])
    assert again.exit_code == 0, again.output
    assert " ".join(again.output.split()) == (
        f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate"
    )
