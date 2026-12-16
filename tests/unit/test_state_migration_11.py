import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from support.schemas import migrated_through_every_step
from test_state_migration import copy_of
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import _LEASE_COLUMNS, STATE_MIGRATIONS

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
runner = CliRunner()

_COLUMNS_V10 = (
    "rowid, id, kind, title, status, priority, ordinal, target_repo, acceptable_models, "
    "frontmatter_json, claimed_from, review, fix, merge, outcome, verdict, fix_for, "
    "review_cycles, merge_attempts, step_failures, branch, requires, land_order, created_at, "
    "updated_at, rev, on_target"
)


def _failed_question(node_id: str) -> str:
    return f"{node_id} failed: abandon, or investigate?"


# Each decision: (id, status, question, subject).
DECISIONS = [
    ("D-ANSWERED", "ANSWERED", _failed_question("ANSWERED"), "ANSWERED"),
    ("D-REOPENED", "ANSWERED", _failed_question("REOPENED"), "REOPENED"),
    ("D-REOPENED-AGAIN", "ANSWERED", _failed_question("REOPENED"), "REOPENED"),
    ("D-OPEN", "OPEN", _failed_question("STILL-OPEN"), "STILL-OPEN"),
    ("D-WITHDRAWN", "WITHDRAWN", _failed_question("WITHDRAWN"), "WITHDRAWN"),
    ("D-OTHER", "ANSWERED", "OTHER was DEFERRED: drop the edge?", "OTHER"),
    ("D-ELSEWHERE", "ANSWERED", _failed_question("NONE"), "LANDED"),
]
INVESTIGATIONS = {"ANSWERED": 1, "REOPENED": 2}


def _schema_10(db_file: Path) -> None:
    """The file 0.3.0 wrote, carried through every migration up to schema 10, holding a node in
    each shape the backfill reads, every column given a value of its own."""
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        for version in range(2, 10):
            script = STATE_MIGRATIONS[version]
            assert isinstance(script, str)
            conn.executescript(script)
        rewrite = STATE_MIGRATIONS[10]
        assert callable(rewrite)
        rewrite(conn)
        # A deleted first row leaves a rowid gap, so a copy that renumbers rowids shows.
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('GAP', 'task', 'gap')")
        tasks = [
            ("ANSWERED", "FAILED", None, 0),
            ("REOPENED", "READY", None, 0),
            ("STILL-OPEN", "FAILED", None, 0),
            ("WITHDRAWN", "FAILED", None, 0),
            ("OTHER", "DEFERRED", None, 1),
            ("NONE", "IMPLEMENTED", None, 0),
            ("LANDED", "REVIEWING", "LANDED", 1),
        ]
        for i, (node_id, status, claimed_from, on_target) in enumerate(tasks):
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, priority, ordinal, target_repo, "
                "acceptable_models, frontmatter_json, claimed_from, review, fix, merge, outcome, "
                "verdict, fix_for, review_cycles, merge_attempts, step_failures, branch, "
                "requires, land_order, created_at, updated_at, rev, on_target) VALUES "
                "(?, 'task', ?, ?, ?, ?, 'backend', '[\"strong\"]', ?, ?, 1, 0, 'parent', "
                "'reject', 'needs work', 'merge_failed', ?, ?, ?, ?, '[\"gpu\"]', '[\"a\"]', "
                "'2026-01-01 00:00:00', '2026-01-02 00:00:00', ?, ?)",
                (
                    node_id,
                    f"task {node_id}",
                    status,
                    10 + i,
                    i,
                    json.dumps({"k": i}),
                    claimed_from,
                    i + 1,
                    i + 2,
                    i + 3,
                    f"tm/{node_id}",
                    i + 7,
                    on_target,
                ),
            )
        for decision_id, status, question, subject in DECISIONS:
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, review, fix, frontmatter_json) "
                "VALUES (?, 'decision', ?, ?, 0, 0, ?)",
                (decision_id, question, status, json.dumps({"decision": {"subject": subject}})),
            )
        conn.execute("DELETE FROM nodes WHERE id = 'GAP'")
        conn.execute(
            "INSERT INTO nodes_fts (rowid, node_id, title, frontmatter_text, content_text) "
            "SELECT rowid, id, title, frontmatter_json, '' FROM nodes"
        )
        conn.execute(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES ('ANSWERED', 'body', 1, '## Body', 'x')"
        )
        # Lapsed, since a live lease refuses the migration.
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, account_id, worktree_path, "
            "branch_name, acquired_at, last_heartbeat, ttl_seconds, action, review_hash, model, "
            "token) VALUES ('LANDED', 'a', 's', 'acc', '/wt', 'tm/LANDED', "
            "'2000-01-01 00:00:00', '2000-01-01 00:00:00', 1, 'review', 'h', 'strong', 't')"
        )
        conn.execute(
            "INSERT INTO file_locks (file_path, task_id, lock_type) VALUES ('.:a.py', 'LANDED', "
            "'write')"
        )
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, account_id, worktree_path, "
            "branch_name, acquired_at, last_heartbeat, ttl_seconds, action, review_hash, model, "
            "token) VALUES ('NONE', 'a', 's', 'acc', '/wt', 'tm/NONE', "
            "'2000-01-01 00:00:00', '2000-01-01 00:00:00', 1, 'implement', 'h', 'strong', 't')"
        )
        conn.execute(
            "INSERT INTO file_locks (file_path, task_id, lock_type) VALUES ('.:b.py', 'NONE', "
            "'write')"
        )
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
    finally:
        conn.close()


def _rows(db_file: Path, query: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_file)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def _write(db_file: Path, statement: str) -> None:
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _schema_10_estate(tm_dir: Path) -> None:
    _schema_10(tm_dir / "state.db")


def _migrate(root: Path) -> None:
    result = runner.invoke(app, ["db", "migrate", "--path", str(root)])
    assert result.exit_code == 0, result.output
    said = " ".join(result.output.split())
    assert "Migrated state.db from schema 10;" in said


def _migrated_estate(tm_dir: Path) -> None:
    root = tm_dir.parent / "root"
    _schema_10_estate(root / ".taskmanager")
    _migrate(root)
    shutil.copytree(root / ".taskmanager", tm_dir, dirs_exist_ok=True)


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    copy_of("schema-10-every-node-shape", _schema_10_estate, tmp_path / ".taskmanager")
    return tmp_path


@pytest.fixture
def migrated(tmp_path: Path) -> Path:
    copy_of("schema-11-migrated", _migrated_estate, tmp_path / ".taskmanager")
    return tmp_path


def test_migration_11_keeps_every_column_of_every_node_lease_lock_and_section(
    estate: Path,
) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    # The merge words step moves the review claimed from LANDED to DONE and releases its lease,
    # and `tm db migrate` raises decision-owed-review-LANDED on it.
    tables = {
        "nodes": f"SELECT {_COLUMNS_V10} FROM nodes WHERE id NOT LIKE '%LANDED' ORDER BY id",
        "nodes_fts": "SELECT rowid, * FROM nodes_fts WHERE node_id NOT LIKE '%LANDED' "
        "ORDER BY rowid",
        "leases": f"SELECT {_LEASE_COLUMNS} FROM leases WHERE task_id <> 'LANDED'",
        "file_locks": "SELECT file_path, task_id FROM file_locks WHERE task_id <> 'LANDED'",
        "node_sections": "SELECT * FROM node_sections WHERE node_id <> 'LANDED'",
    }
    before = {name: _rows(state_db, query) for name, query in tables.items()}
    assert all(before.values())
    assert {row[-1] for row in before["nodes"]} == {0, 1}

    _migrate(estate)

    assert migrated_through_every_step(state_db)
    after = tables | {"nodes": tables["nodes"].replace("land_order", "merge_order")}
    assert {name: _rows(state_db, query) for name, query in after.items()} == before
    assert _rows(state_db, "SELECT status FROM nodes WHERE id = 'LANDED'") == [("DONE",)]


def test_migration_11_counts_each_failure_of_a_node_the_owner_answered_as_an_investigation(
    estate: Path,
) -> None:
    state_db = estate / ".taskmanager" / "state.db"

    _migrate(estate)

    stored = dict(
        _rows(state_db, "SELECT id, investigations FROM nodes WHERE kind = 'task' ORDER BY id")
    )
    assert stored == {
        node_id: INVESTIGATIONS.get(node_id, 0)
        for node_id in (
            "ANSWERED",
            "REOPENED",
            "STILL-OPEN",
            "WITHDRAWN",
            "OTHER",
            "NONE",
            "LANDED",
        )
    }
    assert _rows(state_db, "SELECT DISTINCT resume_at FROM nodes") == [(None,)]
    with DatabaseManager(estate / ".taskmanager") as db:
        nodes = {n.id: n for n in NodeRepository(db).list_nodes()}
    assert {node_id: n.investigations for node_id, n in nodes.items() if n.investigations} == (
        INVESTIGATIONS
    )


def test_after_migration_11_a_failed_node_is_claimed_into_its_investigation(estate: Path) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    investigating = (
        "UPDATE nodes SET status = 'INVESTIGATING', claimed_from = 'FAILED' WHERE id = 'ANSWERED'"
    )
    lease = (
        "INSERT INTO leases (task_id, agent_id, session_id, branch_name, action, token) "
        "VALUES ('STILL-OPEN', 'a', 's', 'b', 'investigate', 't2')"
    )
    for refused in (investigating, lease):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            _write(state_db, refused)
    for column in ("investigations", "resume_at"):
        with pytest.raises(sqlite3.OperationalError, match=f"no such column: {column}"):
            _rows(state_db, f"SELECT {column} FROM nodes")

    _migrate(estate)

    _write(state_db, investigating)
    _write(state_db, lease)
    assert _rows(state_db, "SELECT status, claimed_from FROM nodes WHERE id = 'ANSWERED'") == [
        ("INVESTIGATING", "FAILED")
    ]
    assert _rows(state_db, "SELECT action FROM leases WHERE task_id = 'STILL-OPEN'") == [
        ("investigate",)
    ]
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _write(
            state_db,
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, action, token) "
            "VALUES ('NONE', 'a', 's', 'b', 'blocked', 't3')",
        )


@pytest.mark.parametrize("status", ["READY", "IMPLEMENTED", "REVIEWED", "FIXED"])
def test_after_migration_11_resume_at_takes_a_stable_status(migrated: Path, status: str) -> None:
    state_db = migrated / ".taskmanager" / "state.db"

    _write(state_db, f"UPDATE nodes SET resume_at = '{status}' WHERE id = 'STILL-OPEN'")

    assert _rows(state_db, "SELECT resume_at FROM nodes WHERE id = 'STILL-OPEN'") == [(status,)]


@pytest.mark.parametrize(
    "status",
    ["IMPLEMENTING", "MERGING", "INVESTIGATING", "LANDED", "COMPLETED", "FAILED", "DEFERRED", ""],
)
def test_after_migration_11_resume_at_refuses_anything_else(migrated: Path, status: str) -> None:
    state_db = migrated / ".taskmanager" / "state.db"

    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _write(state_db, f"UPDATE nodes SET resume_at = '{status}' WHERE id = 'STILL-OPEN'")
    assert _rows(state_db, "SELECT resume_at FROM nodes WHERE id = 'STILL-OPEN'") == [(None,)]


def test_after_migration_11_investigations_is_a_count_never_below_zero(migrated: Path) -> None:
    state_db = migrated / ".taskmanager" / "state.db"

    _write(state_db, "UPDATE nodes SET investigations = 3 WHERE id = 'NONE'")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _write(state_db, "UPDATE nodes SET investigations = -1 WHERE id = 'NONE'")

    assert _rows(state_db, "SELECT investigations FROM nodes WHERE id = 'NONE'") == [(3,)]


@pytest.mark.parametrize(
    ("status", "claimed_from"),
    [
        ("INVESTIGATING", "READY"),
        ("INVESTIGATING", None),
        ("IMPLEMENTING", "FAILED"),
        ("FAILED", "FAILED"),
    ],
)
def test_after_migration_11_only_an_investigation_is_claimed_from_failed(
    migrated: Path, status: str, claimed_from: str | None
) -> None:
    state_db = migrated / ".taskmanager" / "state.db"

    conn = sqlite3.connect(state_db)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(
                "UPDATE nodes SET status = ?, claimed_from = ? WHERE id = 'NONE'",
                (status, claimed_from),
            )
    finally:
        conn.close()
    assert _rows(state_db, "SELECT status, claimed_from FROM nodes WHERE id = 'NONE'") == [
        ("IMPLEMENTED", None)
    ]


def test_migration_11_leaves_legacy_alter_table_off(estate: Path) -> None:
    conn = sqlite3.connect(estate / ".taskmanager" / "state.db")
    try:
        script = STATE_MIGRATIONS[11]
        assert isinstance(script, str)
        conn.executescript(script)

        assert conn.execute("PRAGMA legacy_alter_table").fetchone() == (0,)
    finally:
        conn.close()
