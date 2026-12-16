import hashlib
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.leases import take_lease
from support.schemas import from_a_newer_tm
from support.seeds import checkpoint
from typer.testing import CliRunner

from taskmanager.cli.main import app, main
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.models import (
    Condition,
    Finding,
    Job,
    Lease,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
)
from taskmanager.core.status import DecisionStatus, FindingState, JobKind, Severity, Status
from taskmanager.db import schema as state_schema
from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager, StateSchemaTooNew, StateSchemaTooOld
from taskmanager.db.graph_reader import read_graph
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.db.schema import REGISTRY_SENTINEL, SCHEMA_VERSION, STATE_MIGRATIONS
from taskmanager.db.state_registry import applied_through, newest_legacy_version, steps
from taskmanager.web.app import create_app

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
LAST_STEP = steps()[-1].name
runner = CliRunner()

_built: dict[str, Path] = {}


def _template_dir(taskmanager_dir: Path) -> Path:
    """Beside the test's `tmp_path`, so the descriptor guard watches what building a template
    leaves open. An xdist worker's base temp is shared by its siblings, hence the pid."""
    run = next(p for p in taskmanager_dir.parents if p.parent.name.startswith("pytest-of-"))
    return run / f"schema-templates-{os.getpid()}"


def copy_of(name: str, build: Callable[[Path], None], taskmanager_dir: Path) -> None:
    """The `.taskmanager` directory `build` writes, built on first use under `name`, copied into
    `taskmanager_dir`."""
    if name not in _built:
        template = _template_dir(taskmanager_dir) / name
        build(template)
        # A connection tm left open would checkpoint into the template when it is collected.
        checkpoint(template)
        for log in template.rglob("*.db-*"):
            log.unlink()
        _built[name] = template
    taskmanager_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(_built[name], taskmanager_dir, symlinks=True, dirs_exist_ok=True)


def _build_v1_estate(taskmanager_dir: Path) -> None:
    copy_of("v1", _write_v1_estate, taskmanager_dir)


def _write_v1_estate(taskmanager_dir: Path) -> None:
    """A `state.db` shaped exactly like 0.3.0 wrote it: the frozen schema, at its own version,
    with no `rev` column and no trigger this version added."""
    taskmanager_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()


def _repo(memory_estate: DatabaseManager) -> NodeRepository:
    return NodeRepository(memory_estate)


def _rev(repo: NodeRepository, node_id: str) -> int:
    with repo.db.get_state_connection() as conn:
        row = conn.execute("SELECT rev FROM nodes WHERE id = ?", (node_id,)).fetchone()
    assert row is not None
    return row[0]


def _sqlite_master_rows(db: DatabaseManager) -> list[tuple[str, str, str, str]]:
    with db.get_state_connection() as conn:
        return conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name IN ('nodes', 'node_findings', 'reservations', 'leases', "
            "'file_locks', 'jobs', 'idx_jobs_node', 'verification_results', "
            "'state_steps_applied') "
            "OR name LIKE 'trg_%rev%' "
            "ORDER BY name"
        ).fetchall()


def test_migrated_v1_estate_matches_a_fresh_init(
    tmp_path: Path, memory_estate: DatabaseManager
) -> None:
    old = tmp_path / "old"
    _build_v1_estate(old)
    conn = sqlite3.connect(old / "state.db")
    try:
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T1', 'task', 't')")
        conn.commit()
        assert conn.execute("SELECT merge FROM nodes").fetchall() == [("main",)]
    finally:
        conn.close()
    with DatabaseManager(old) as migrated:
        assert migrated.migrate_state() == 1
        with migrated.get_state_connection() as conn:
            assert applied_through(conn, LAST_STEP)
            assert conn.execute("SELECT merge FROM nodes").fetchall() == [("spec",)]

        with memory_estate.get_state_connection() as conn:
            assert applied_through(conn, LAST_STEP)

        assert _sqlite_master_rows(migrated) == _sqlite_master_rows(memory_estate)


def _build_v2_estate(taskmanager_dir: Path) -> None:
    copy_of("v2", _write_v2_estate, taskmanager_dir)


def _build_v2_seeded_estate(taskmanager_dir: Path) -> None:
    copy_of("v2-seeded", _write_v2_seeded_estate, taskmanager_dir)


def _write_v2_seeded_estate(taskmanager_dir: Path) -> None:
    _write_v2_estate(taskmanager_dir)
    _seed_every_v2_status(taskmanager_dir)


def _write_v2_estate(taskmanager_dir: Path) -> None:
    """A `state.db` at schema 2, as 0.3.3 wrote it: its `nodes` CHECK has no LANDED."""
    _write_v1_estate(taskmanager_dir)
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        conn.executescript(STATE_MIGRATIONS[2])
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()


def _v2_name(status: Status) -> str:
    """The status as schema 2 stored it: the end state was COMPLETED."""
    return "COMPLETED" if status is Status.DONE else status.value


def _seed_every_v2_status(taskmanager_dir: Path) -> None:
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        # A deleted first row leaves a rowid gap, so a copy that renumbers rowids shows.
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('GAP', 'task', 'gap')")
        cycle = [s for s in Status if s is not Status.INVESTIGATING]
        for i, status in enumerate(cycle):
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, priority, ordinal, target_repo, "
                "frontmatter_json, claimed_from, review, fix, merge, outcome, verdict, fix_for, "
                "review_cycles, merge_attempts, step_failures, branch, requires, land_order, "
                "created_at, updated_at) VALUES (?, 'task', ?, ?, ?, ?, 'backend', '{\"k\": 1}', "
                "'READY', 1, 0, 'parent', 'reject', 'needs work', 'reject', 2, 1, 1, ?, "
                "'[\"gpu\"]', '[\"a\"]', '2026-01-01 00:00:00', '2026-01-02 00:00:00')",
                (f"T{i:02}", f"task {status}", _v2_name(status), 10 + i, i, f"tm/T{i:02}"),
            )
        for status in DecisionStatus:
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status) VALUES (?, 'decision', ?, ?)",
                (f"D-{status}", f"decision {status}", status.value),
            )
        conn.execute("DELETE FROM nodes WHERE id = 'GAP'")
        conn.execute("UPDATE nodes SET title = title || '!' WHERE id = 'T00'")
        conn.execute(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES ('T00', 'body', 1, '## Body', 'x')"
        )
        conn.execute(
            "INSERT INTO node_relations (source_id, target_id, relation_type) "
            "VALUES ('T00', 'T01', 'depends_on')"
        )
        conn.execute(
            "INSERT INTO node_verifications (node_id, verification_type, target_path) "
            "VALUES ('T00', 'file_exists', 'a.py')"
        )
        conn.execute(
            "INSERT INTO node_conditions (node_id, idx, needs, command) "
            "VALUES ('T00', 0, 'X', 'true')"
        )
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat) "
            "VALUES ('J1', 'land', 'T00', 'backend', 'main', 'running', '2026-01-01 00:00:00')"
        )
        conn.execute("INSERT INTO nodes_fts (rowid, node_id, title) VALUES (1, 'T00', 'task')")
        conn.commit()
    finally:
        conn.close()


def _raw_rows(state_db: Path) -> dict[str, list[tuple[object, ...]]]:
    conn = sqlite3.connect(state_db)
    try:
        return {
            "nodes": conn.execute("SELECT rowid, * FROM nodes ORDER BY id").fetchall(),
            "node_sections": conn.execute("SELECT * FROM node_sections").fetchall(),
            "node_relations": conn.execute("SELECT * FROM node_relations").fetchall(),
            "node_verifications": conn.execute("SELECT * FROM node_verifications").fetchall(),
            "node_conditions": conn.execute("SELECT * FROM node_conditions").fetchall(),
            "jobs": conn.execute("SELECT * FROM jobs").fetchall(),
        }
    finally:
        conn.close()


# `SELECT rowid, * FROM nodes` before schema 5: rowid, then its columns, `rev` last.
_STATUS_AT = 4
_CLAIMED_FROM_AT = 10
_MERGE_AT = 13
_FIX_FOR_AT = 16
# `rev` once schema 5, 11 and 13 have added `on_target`, `investigations`, `resume_at` and
# `fix_disputed` after it, with `updated_at` before it.
_REV_AFTER_AT = -5
_UPDATED_AFTER_AT = -6
# What a migration that stamps its writes reads as now.
_STAMP = "2026-12-01T09:30:00+00:00"


def _as_migrated(
    rows: dict[str, list[tuple[object, ...]]],
) -> dict[str, list[tuple[object, ...]]]:
    """`rows` as the current schema stores them: a node's `merge` of `main` reads `spec`;
    schema 5's `on_target` is set on a node landed, completed or in a review claimed from LANDED,
    whose `rev` that write moves on by one; schema 11's `investigations` and `resume_at` follow
    it unset, since these rows hold no answered failure; schema 13's `fix_disputed` unset;
    schema 14's `stage` on every relation, each holding every step; schema 22's proof of each
    verification row, whose insert moves its node's `rev` on by one; and the merge words step's
    `review_counted`, set on a review claimed from IMPLEMENTED or from a rejection's fix, and its
    `resync_json`, empty on every node."""
    proofs: dict[object, int] = {}
    for row in rows["node_verifications"]:
        proofs[row[1]] = proofs.get(row[1], 0) + 1

    def schema_5(r: tuple[object, ...]) -> tuple[object, ...]:
        landed = r[_STATUS_AT] in ("LANDED", "COMPLETED") or (
            r[_STATUS_AT] == "REVIEWING" and r[_CLAIMED_FROM_AT] == "LANDED"
        )
        merge = "spec" if r[_MERGE_AT] == "main" else r[_MERGE_AT]
        rev = r[-1]
        assert isinstance(rev, int)
        return (
            *r[:_MERGE_AT],
            merge,
            *r[_MERGE_AT + 1 : -1],
            rev + landed + proofs.get(r[1], 0),
            int(landed),
            0,
            None,
            0,
        )

    def _done(r: tuple[object, ...]) -> tuple[object, ...]:
        """The merge words step reads a COMPLETED node as DONE."""
        status = "DONE" if r[_STATUS_AT] == "COMPLETED" else r[_STATUS_AT]
        return (*r[:_STATUS_AT], status, *r[_STATUS_AT + 1 :])

    # These rows hold no failed node and no container on its target, so a node owes its review
    # only at LANDED or claimed from it.
    owed = {
        str(r[1]): str(r[_STATUS_AT])
        for r in rows["nodes"]
        if "LANDED" in (r[_STATUS_AT], r[_CLAIMED_FROM_AT])
    }

    def _owed_done(r: tuple[object, ...]) -> tuple[object, ...]:
        """The merge words step moves a node whose review is owed to DONE now, out of its step; its
        update and the `:merge` section it writes each move its `rev` on by one."""
        if r[1] not in owed:
            return r
        rev = r[_REV_AFTER_AT]
        assert isinstance(rev, int)
        return (
            *r[:_STATUS_AT],
            "DONE",
            *r[_STATUS_AT + 1 : _CLAIMED_FROM_AT],
            None,
            *r[_CLAIMED_FROM_AT + 1 : _UPDATED_AFTER_AT],
            _STAMP,
            rev + 2,
            *r[_REV_AFTER_AT + 1 :],
        )

    def _review_counted(r: tuple[object, ...]) -> int:
        return int(
            r[_STATUS_AT] == "REVIEWING"
            and (
                r[_CLAIMED_FROM_AT] == "IMPLEMENTED"
                or (r[_CLAIMED_FROM_AT] == "FIXED" and r[_FIX_FOR_AT] == "reject")
            )
        )

    def _ordinal(node_id: str) -> int:
        held = [int(str(r[2])) for r in rows["node_sections"] if r[0] == node_id]
        return max(held, default=0) + 1

    return {
        **rows,
        "nodes": [
            (*_owed_done(_done(schema_5(r))), _review_counted(r), "{}") for r in rows["nodes"]
        ],
        "node_sections": [
            *rows["node_sections"],
            *(
                (
                    node_id,
                    "merge",
                    _ordinal(node_id),
                    "## Merge",
                    f"owed: review (migrated from {was})",
                )
                for node_id, was in sorted(owed.items())
            ),
        ],
        "node_relations": [(*r, "claim") for r in rows["node_relations"]],
        "jobs": [
            (r[0], "merge" if r[1] == "land" else r[1], *r[2:], None, None, "[]")
            for r in rows["jobs"]
        ],
    }


def _write_landed(state_db: Path, status: str, claimed_from: str | None) -> None:
    conn = sqlite3.connect(state_db)
    try:
        conn.execute(
            "UPDATE nodes SET status = ?, claimed_from = ? WHERE id = 'T00'",
            (status, claimed_from),
        )
        conn.commit()
    finally:
        conn.close()


def test_migrate_schema_2_estate_keeps_every_row_and_column_but_merge_main_unchanged(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    _build_v2_seeded_estate(old)
    before = _raw_rows(old / "state.db")
    seeded = {row[4] for row in before["nodes"]}
    assert seeded == {_v2_name(s) for s in Status if s is not Status.INVESTIGATING} | set(
        DecisionStatus
    )
    assert {row[_MERGE_AT] for row in before["nodes"]} == {"parent", "main"}

    with DatabaseManager(old) as db:
        assert db.migrate_state() == 2
        with db.get_state_connection() as conn:
            assert applied_through(conn, LAST_STEP)
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0

    assert _raw_rows(old / "state.db") == _as_migrated(before)
    assert all(before.values())


def test_migrate_schema_2_estate_on_a_foreign_keys_on_build_keeps_every_child_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old"
    _build_v2_seeded_estate(old)
    before = _raw_rows(old / "state.db")
    real_connect = sqlite3.connect

    # What a SQLite compiled with SQLITE_DEFAULT_FOREIGN_KEYS=1 hands back.
    def connect_foreign_keys_on(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect_foreign_keys_on)
    with DatabaseManager(old) as db:
        assert db.migrate_state() == 2
        with db.get_state_connection() as conn:
            assert applied_through(conn, LAST_STEP)
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    assert _raw_rows(old / "state.db") == _as_migrated(before)
    assert all(before.values())


@pytest.mark.parametrize(
    ("status", "claimed_from"),
    [("LANDED", None), ("REVIEWING", "LANDED")],
    ids=["landed-node", "review-claimed-from-landed"],
)
def test_migrate_schema_2_estate_then_write_landed_is_refused(
    tmp_path: Path, status: str, claimed_from: str | None
) -> None:
    old = tmp_path / "old"
    _build_v2_seeded_estate(old)

    with DatabaseManager(old) as db:
        assert db.migrate_state() == 2

    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        _write_landed(old / "state.db", status, claimed_from)


def _build_v3_estate(taskmanager_dir: Path) -> None:
    copy_of("v3", _write_v3_estate, taskmanager_dir)


def _write_v3_estate(taskmanager_dir: Path) -> None:
    """A `state.db` at schema 3, as 0.3.7 wrote it: its `merge` CHECK takes `main`, not `spec`,
    and it holds a task and decisions on `main` beside tasks on `parent`."""
    _write_v2_seeded_estate(taskmanager_dir)
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        conn.executescript(STATE_MIGRATIONS[3])
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, merge) "
            "VALUES ('M1', 'task', 'on main', 'LANDED', 'main')"
        )
        conn.commit()
    finally:
        conn.close()


_MERGE_COLUMN_V3 = "DEFAULT 'main' CHECK (merge IN ('parent', 'main'))"
_MERGE_COLUMN_V4 = "DEFAULT 'spec' CHECK (merge IN ('parent', 'spec'))"


def _dump(state_db: Path) -> list[str]:
    # Sorted: a rebuild recreates `nodes`'s own trigger, which moves its line in the dump.
    conn = sqlite3.connect(state_db)
    try:
        return sorted(conn.iterdump())
    finally:
        conn.close()


def _dump_as_migrated(state_db: Path, scratch: Path) -> list[str]:
    """`state_db`'s dump with every `main` merge value, and the column's CHECK, read as schema
    4 holds them, then schema 5's `on_target`, schema 6's findings, schema 7's checks and notes,
    schema 8's rebuilt checks, schema 9's reservations, schema 11's rebuilt nodes and leases,
    schema 13's `fix_disputed`, schema 14's relation `stage`, schema 15's `verification_results`
    and schema 16's finding `tip` added, schema 17's `jobs` rebuilt, schema 18's finding `rule`
    and checks dropped, schema 19's lease `investigate_hash`, schema 20's finding ruling and
    schema 21's lease `claim_ready_at` added, schema 22's proof of each verification row, and
    every state step applied and recorded; every other line as it is, since schema 10 rewrites
    only Claude ids and schema 12 only wrapped commands, and these rows hold neither."""
    shutil.copyfile(state_db, scratch)
    conn = sqlite3.connect(scratch)
    try:
        # Dropped for the rewrite, so it does not bump `rev`, and recreated from its own text.
        (trigger,) = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'trg_nodes_rev'"
        ).fetchone()
        conn.execute("DROP TRIGGER trg_nodes_rev")
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute("UPDATE nodes SET merge = 'spec' WHERE merge = 'main'")
        conn.execute(trigger)
        conn.commit()
        conn.executescript(STATE_MIGRATIONS[5])
        conn.executescript(STATE_MIGRATIONS[6])
        conn.executescript(STATE_MIGRATIONS[7])
        conn.executescript(STATE_MIGRATIONS[8])
        conn.executescript(STATE_MIGRATIONS[9])
        conn.executescript(STATE_MIGRATIONS[11])
        conn.executescript(STATE_MIGRATIONS[13])
        relation_stage = STATE_MIGRATIONS[14]
        assert callable(relation_stage)
        relation_stage(conn)
        conn.commit()
        conn.executescript(STATE_MIGRATIONS[15])
        conn.executescript(STATE_MIGRATIONS[16])
        conn.executescript(STATE_MIGRATIONS[17])
        retired = STATE_MIGRATIONS[18]
        assert callable(retired)
        retired(conn)
        conn.commit()
        conn.executescript(STATE_MIGRATIONS[19])
        conn.executescript(STATE_MIGRATIONS[20])
        conn.executescript(STATE_MIGRATIONS[21])
        proofs = STATE_MIGRATIONS[22]
        assert callable(proofs)
        proofs(conn)
        state_registry.seed(conn, 22)
        for step in steps():
            state_registry.apply(conn, step)
        conn.commit()
    finally:
        conn.close()
    return sorted(line.replace(_MERGE_COLUMN_V3, _MERGE_COLUMN_V4) for line in _dump(scratch))


def test_migrate_schema_3_estate_rewrites_main_to_spec_and_changes_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both migrations of this estate stamp their proofs, so the two dumps compare at one instant.
    for stamps in (state_schema, state_registry):
        monkeypatch.setattr(stamps, "to_db_timestamp", lambda: _STAMP)
    old = tmp_path / "old"
    _build_v3_estate(old)
    state_db = old / "state.db"
    before_dump = _dump(state_db)
    before = _raw_rows(state_db)
    on_main = sorted(row[1] for row in before["nodes"] if row[_MERGE_AT] == "main")
    assert {"M1", "D-OPEN"} <= set(on_main)
    assert any(row[_MERGE_AT] == "parent" for row in before["nodes"])
    expected = _dump_as_migrated(state_db, tmp_path / "expected.db")
    assert expected != before_dump

    with DatabaseManager(old) as db:
        assert db.migrate_state() == 3

    conn = sqlite3.connect(state_db)
    try:
        assert applied_through(conn, LAST_STEP)
        merges = dict(conn.execute("SELECT id, merge FROM nodes").fetchall())
    finally:
        conn.close()
    assert set(merges.values()) == {"parent", "spec"}
    assert {merges[node_id] for node_id in on_main} == {"spec"}
    assert _dump(state_db) == expected
    assert _raw_rows(state_db) == _as_migrated(before)

    backup = old / "state.db.schema3.bak"
    assert _user_version(backup) == 3
    assert _dump(backup) == before_dump


# Each node a schema-4 estate holds: its kind, status, the status its step was claimed from, its
# outcome and fix_for, the one job row it has as (kind, state), and the `on_target` schema 5 gives
# it. A rollup moving a container back keeps its outcome and fix_for, as R and MI hold them.
_LAND = ("land", "succeeded")
_V4_NODES: dict[str, tuple[str, str, str | None, str | None, str | None, Any, int]] = {
    "L": ("plan", "LANDED", None, None, None, None, 1),
    "C": ("plan", "COMPLETED", None, None, None, None, 1),
    "RL": ("plan", "REVIEWING", "LANDED", None, None, None, 1),
    "RV": ("plan", "REVIEWED", None, "reject", None, _LAND, 1),
    "RA": ("plan", "REVIEWED", None, "approve", "reject", _LAND, 1),
    "FI": ("plan", "FIXING", "REVIEWED", "reject", "reject", _LAND, 1),
    "FX": ("plan", "FIXED", None, "reject", "reject", _LAND, 1),
    "SF": ("spec", "FIXED", None, "reject", "reject", _LAND, 1),
    "RF": ("plan", "REVIEWING", "FIXED", "reject", "reject", _LAND, 1),
    "MF": ("plan", "MERGING", "FIXED", "reject", "reject", _LAND, 1),
    "MR": ("plan", "MERGING", "REVIEWED", "approve", "reject", _LAND, 1),
    "RV-UNLANDED": ("plan", "REVIEWED", None, "reject", None, None, 0),
    "FX-UNLANDED": ("plan", "FIXED", None, "reject", "reject", None, 0),
    "RV-LAND-FAILED": ("plan", "REVIEWED", None, "reject", None, ("land", "own_defect"), 0),
    "RV-SYNCED": ("plan", "REVIEWED", None, "reject", None, ("sync", "succeeded"), 0),
    "RM": ("plan", "REVIEWED", None, "merge_failed", "reject", _LAND, 0),
    "MI": ("plan", "MERGING", "IMPLEMENTED", "reject", "reject", _LAND, 0),
    "MA": ("plan", "MERGING", "REVIEWED", "approve", "merge_failed", _LAND, 0),
    "TF": ("task", "FIXED", None, "reject", "reject", _LAND, 0),
    "R": ("plan", "READY", None, "reject", "reject", _LAND, 0),
}


def _build_v4_estate(taskmanager_dir: Path) -> None:
    copy_of("v4", _write_v4_estate, taskmanager_dir)


def _write_v4_estate(taskmanager_dir: Path) -> None:
    """A `state.db` at schema 4: no `on_target` column."""
    _write_v1_estate(taskmanager_dir)
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        for version in (2, 3, 4):
            conn.executescript(STATE_MIGRATIONS[version])
        for node_id, (kind, status, claimed_from, outcome, fix_for, job, _) in _V4_NODES.items():
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, claimed_from, outcome, fix_for) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (node_id, kind, node_id, status, claimed_from, outcome, fix_for),
            )
            if job is not None:
                conn.execute(
                    "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat) "
                    "VALUES (?, ?, ?, 'api', 'main', ?, '2026-01-01 00:00:00')",
                    (f"job-{node_id}", job[0], node_id, job[1]),
                )
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
    finally:
        conn.close()


def test_migrate_schema_4_estate_puts_on_target_only_what_has_surely_landed(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    _build_v4_estate(old)

    with DatabaseManager(old) as db:
        assert db.migrate_state() == 4
        with db.get_state_connection() as conn:
            on_target = dict(conn.execute("SELECT id, on_target FROM nodes").fetchall())

    assert on_target == {node_id: row[-1] for node_id, row in _V4_NODES.items()}


def _build_v7_estate(taskmanager_dir: Path) -> None:
    copy_of("v7", _write_v7_estate, taskmanager_dir)


def _write_v7_estate(taskmanager_dir: Path) -> None:
    """A `state.db` at schema 7: its checks take `red` and `green` only."""
    _write_v1_estate(taskmanager_dir)
    conn = sqlite3.connect(taskmanager_dir / "state.db")
    try:
        for version in range(2, 8):
            conn.executescript(STATE_MIGRATIONS[version])
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T1', 'task', 't')")
        conn.executemany(
            "INSERT INTO node_checks (node_id, number, deleted, result, test) VALUES (?, ?, ?, ?, ?)",
            [("T1", 1, "a.py:3", "green", None), ("T1", 2, "a.py:3", "red", "test_a")],
        )
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
    finally:
        conn.close()


_WAIVED = "INSERT INTO node_checks VALUES ('T1', 3, 'a.py:9', 'waived', 'a log line')"


def test_schema_8_keeps_every_check_a_schema_7_estate_holds_and_then_takes_a_waived_one(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    _build_v7_estate(old)
    conn = sqlite3.connect(old / "state.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute(_WAIVED)
        before = conn.execute("SELECT * FROM node_checks ORDER BY number").fetchall()
    finally:
        conn.close()

    rebuilt = STATE_MIGRATIONS[8]
    assert isinstance(rebuilt, str)
    conn = sqlite3.connect(old / "state.db")
    try:
        conn.executescript(rebuilt)
        assert conn.execute("SELECT * FROM node_checks ORDER BY number").fetchall() == before
        rev = conn.execute("SELECT rev FROM nodes WHERE id = 'T1'").fetchone()[0]
        conn.execute(_WAIVED)
        assert conn.execute("SELECT rev FROM nodes WHERE id = 'T1'").fetchone()[0] == rev + 1
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            conn.execute("INSERT INTO node_checks VALUES ('T1', 4, 'a.py:9', 'waived', ' ')")
    finally:
        conn.close()


def test_open_current_schema_estate_leaves_the_file_bytes_untouched(estate: Path) -> None:
    estate = estate / ".taskmanager"
    before = (estate / "state.db").read_bytes()

    with DatabaseManager(estate) as again, again.get_state_connection() as conn:
        assert applied_through(conn, LAST_STEP)

    assert (estate / "state.db").read_bytes() == before


def test_uninitialised_directory_is_left_to_tm_init(tmp_path: Path) -> None:
    with DatabaseManager(tmp_path) as db:
        with db.get_state_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            has_nodes = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
            ).fetchone()
        assert has_nodes is None

        db.init_all()
        with db.get_state_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == REGISTRY_SENTINEL
            assert applied_through(conn, LAST_STEP)


def test_two_database_managers_migrate_the_same_estate_exactly_once(tmp_path: Path) -> None:
    estate = tmp_path / "estate"
    _build_v1_estate(estate)

    errors: list[BaseException] = []
    migrated_from: list[int | None] = []
    applied: list[str] = []
    barrier = threading.Barrier(2)

    def migrate_it() -> None:
        try:
            barrier.wait(timeout=5)
            with DatabaseManager(estate) as db:
                migrated_from.append(db.migrate_state())
                applied.extend(db.applied)
        except BaseException as exc:  # noqa: BLE001 -- captured across the thread boundary
            errors.append(exc)

    threads = [threading.Thread(target=migrate_it) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    # The frozen chain runs once; the steps it leaves may be shared between the two, each
    # applied by one of them.
    assert migrated_from.count(1) == 1
    assert set(migrated_from) <= {1, None, REGISTRY_SENTINEL}
    assert sorted(applied) == sorted(s.name for s in steps())
    conn = sqlite3.connect(estate / "state.db")
    try:
        assert applied_through(conn, LAST_STEP)
    finally:
        conn.close()


def test_newer_schema_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    future = tmp_path / "future"
    _build_v1_estate(future)
    conn = sqlite3.connect(future / "state.db")
    conn.execute(f"PRAGMA user_version = {newest_legacy_version() + 1}")
    conn.commit()
    conn.close()
    before = (future / "state.db").read_bytes()

    with (
        pytest.raises(
            StateSchemaTooNew,
            match=rf"state.db is schema {newest_legacy_version() + 1}, newer than this tm",
        ),
        DatabaseManager(future) as db,
        db.get_state_connection(),
    ):
        pass

    # Not just user_version and the rev column: the file's bytes, so a WAL-mode switch (which
    # rewrites the header and adds -wal/-shm) counts as a write too.
    assert (future / "state.db").read_bytes() == before
    assert not (future / "state.db-wal").exists()
    assert not (future / "state.db-shm").exists()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _user_version(state_db: Path) -> int:
    conn = sqlite3.connect(state_db)
    try:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()
    return version


@pytest.mark.parametrize(
    ("schema", "build"), [(1, _build_v1_estate), (2, _build_v2_estate), (3, _build_v3_estate)]
)
def test_open_older_schema_without_migrate_refuses_and_leaves_the_file_untouched(
    tmp_path: Path, schema: int, build: Any
) -> None:
    estate = tmp_path / "estate"
    build(estate)
    before = _sha256(estate / "state.db")

    with (
        pytest.raises(StateSchemaTooOld) as refused,
        DatabaseManager(estate) as db,
        db.get_state_connection(),
    ):
        pass

    assert str(refused.value) == (
        f"state.db is schema {schema}; run `tm db migrate`, which copies it to "
        f"{estate / f'state.db.schema{schema}.bak'} and then applies every state step it lacks "
        "keeping every lease, then run this command again"
    )
    assert _user_version(estate / "state.db") == schema
    assert _sha256(estate / "state.db") == before
    assert sorted(p.name for p in estate.iterdir()) == ["state.db"]


def test_the_web_app_factory_refuses_an_older_schema_at_startup(tmp_path: Path) -> None:
    estate = tmp_path / ".taskmanager"
    _build_v2_estate(estate)
    before = _sha256(estate / "state.db")

    web = create_app(tmp_path)
    with (
        pytest.raises(StateSchemaTooOld, match="state.db is schema 2; run `tm db migrate`"),
        TestClient(web),
    ):
        pass

    assert _user_version(estate / "state.db") == 2
    assert _sha256(estate / "state.db") == before


@pytest.mark.parametrize(
    ("version", "refusal"),
    [(newest_legacy_version() + 1, StateSchemaTooNew), (1, StateSchemaTooOld)],
    ids=["newer", "older"],
)
def test_a_refused_connection_is_closed_not_leaked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, refusal: type[Exception]
) -> None:
    future = tmp_path / "future"
    _build_v1_estate(future)
    conn = sqlite3.connect(future / "state.db")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    conn.close()

    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: opened.append(real_connect(*a, **kw)) or opened[-1]
    )

    with (
        pytest.raises(refusal),
        DatabaseManager(future) as db,
        db.get_state_connection(),
    ):
        pass

    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("SELECT 1")


# One command per registered group, plus the top-level ones that read the estate, each run
# through the console entry so the refusal is what a user sees, not what CliRunner catches.
_ESTATE_COMMANDS: dict[str, list[str]] = {
    "spec": ["spec", "list"],
    "plan": ["plan", "list"],
    "task": ["task", "list"],
    "section": ["section", "get", "S1:body"],
    "run": ["run", "list"],
    "wave": ["wave", "discover", "--session", "s"],
    "verify": ["verify", "list", "S1"],
    "audit": ["audit", "list"],
    "web": ["web", "--no-open"],
    "web export": ["web", "export", "-o", "out.html"],
    "decision": ["decision", "list"],
    "finding": ["finding", "list", "S1"],
    "gate": ["gate", "run", "api", "--spec", "S1"],
    "note": ["note", "list", "S1"],
    "job": ["job", "status", "J1"],
    "merge": ["merge", "start", "S1"],
    "next": ["next"],
    "render": ["render", "S1"],
    "export": ["export", "exported"],
    "db": ["db", "migrate"],
}


def test_every_registered_group_is_covered_by_the_too_new_schema_check() -> None:
    covered = {argv[0] for argv in _ESTATE_COMMANDS.values()}
    groups = {g.typer_instance.info.name for g in app.registered_groups if g.typer_instance}
    # config and harness read the config file alone, never state.db.
    assert groups - covered <= {"config", "harness"}


@pytest.mark.parametrize("argv", _ESTATE_COMMANDS.values(), ids=_ESTATE_COMMANDS.keys())
def test_a_too_new_schema_is_only_its_refusal_from_every_command(
    argv: list[str],
    tmp_path: Path,
    estate: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = estate
    conn = sqlite3.connect(root / ".taskmanager" / "state.db")
    from_a_newer_tm(conn)
    conn.commit()
    conn.close()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["tm", *argv, "-C", str(root)])
    capsys.readouterr()

    with pytest.raises(SystemExit) as exited:
        main()

    out, err = capsys.readouterr()
    assert exited.value.code == 1
    assert err.strip() == (
        "state.db holds state steps this tm does not know: 9999_from_a_newer_tm: upgrade tm"
    ), out + err
    assert out == ""


_OPENING_COMMANDS = {name: argv for name, argv in _ESTATE_COMMANDS.items() if name != "db"}


@pytest.mark.parametrize("argv", _OPENING_COMMANDS.values(), ids=_OPENING_COMMANDS.keys())
def test_an_older_schema_is_only_its_refusal_from_every_command_and_stays_unmigrated(
    argv: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "estate"
    state_db = root / ".taskmanager" / "state.db"
    _build_v2_seeded_estate(root / ".taskmanager")
    before = _sha256(state_db)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["tm", *argv, "-C", str(root)])
    capsys.readouterr()

    with pytest.raises(SystemExit) as exited:
        main()

    out, err = capsys.readouterr()
    assert exited.value.code == 1
    # Rich wraps a line at the terminal width, and the backup path makes this one long.
    assert " ".join(err.split()) == (
        f"state.db is schema 2; run `tm db migrate`, which copies it to "
        f"{root / '.taskmanager' / 'state.db.schema2.bak'} and then applies every state step it "
        "lacks keeping every lease, then run this command again"
    ), out + err
    assert out == ""
    assert _user_version(state_db) == 2
    assert _sha256(state_db) == before
    assert not state_db.with_name("state.db.schema2.bak").exists()


def test_rev_increases_on_status_and_title_change_through_save_node(
    memory_estate: DatabaseManager,
) -> None:
    repo = _repo(memory_estate)
    node = Node(id="T1", kind=NodeKind.TASK, title="Original", status=Status.READY)
    repo.save_node(node)
    rev0 = _rev(repo, "T1")

    repo.save_node(node.model_copy(update={"status": Status.DEFERRED}))
    rev1 = _rev(repo, "T1")
    assert rev1 > rev0

    repo.save_node(node.model_copy(update={"status": Status.DEFERRED, "title": "Renamed"}))
    assert _rev(repo, "T1") > rev1


def test_rev_increases_on_set_section_and_remove_section(memory_estate: DatabaseManager) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    repo.save_section(
        NodeSection(node_id="T1", section_key="body", ordinal=1, header="## Body", content="x")
    )
    rev1 = _rev(repo, "T1")
    assert rev1 > rev0

    assert repo.remove_section("T1", "body")
    assert _rev(repo, "T1") > rev1


def test_rev_increases_on_add_and_remove_verification(memory_estate: DatabaseManager) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    ver = NodeVerification(
        node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path="a.py"
    )
    repo.add_verification(ver)
    rev1 = _rev(repo, "T1")
    assert rev1 > rev0
    assert ver.id is not None

    assert repo.remove_verification("T1", ver.id)
    assert _rev(repo, "T1") > rev1


def test_rev_increases_on_adding_answering_and_replacing_findings(
    memory_estate: DatabaseManager,
) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    repo.add_finding(Finding(node_id="T1", severity=Severity.MINOR, at="a.py:1", breaks="x"))
    rev1 = _rev(repo, "T1")
    assert rev1 > rev0

    assert repo.answer_finding("T1", 1, FindingState.DISPUTED, "why")
    rev2 = _rev(repo, "T1")
    assert rev2 > rev1

    repo.replace_findings("T1", [])
    assert _rev(repo, "T1") > rev2


def test_rev_increases_on_add_and_remove_condition(memory_estate: DatabaseManager) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    added = repo.add_condition(Condition(node_id="T1", needs="X", command="true"))
    rev1 = _rev(repo, "T1")
    assert rev1 > rev0

    assert repo.remove_condition("T1", added.idx)
    assert _rev(repo, "T1") > rev1


def test_rev_increases_on_add_and_remove_dependency_on_both_ends(
    memory_estate: DatabaseManager,
) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T1", status=Status.READY))
    repo.save_node(Node(id="T2", kind=NodeKind.TASK, title="T2", status=Status.READY))
    source_rev0, target_rev0 = _rev(repo, "T1"), _rev(repo, "T2")

    repo.add_relation(
        NodeRelation(source_id="T1", target_id="T2", relation_type=RelationType.DEPENDS_ON)
    )
    source_rev1, target_rev1 = _rev(repo, "T1"), _rev(repo, "T2")
    assert source_rev1 > source_rev0
    assert target_rev1 > target_rev0

    repo.remove_relation("T1", "T2", RelationType.DEPENDS_ON)
    assert _rev(repo, "T1") > source_rev1
    assert _rev(repo, "T2") > target_rev1


def test_rev_increases_on_moving_a_task(memory_estate: DatabaseManager) -> None:
    repo = _repo(memory_estate)
    repo.save_node(Node(id="P1", kind=NodeKind.PLAN, title="P1", status=Status.READY))
    repo.save_node(Node(id="P2", kind=NodeKind.PLAN, title="P2", status=Status.READY))
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T1", status=Status.READY))
    repo.add_relation(
        NodeRelation(source_id="P1", target_id="T1", relation_type=RelationType.CONTAINS)
    )
    rev0 = _rev(repo, "T1")

    repo.remove_relation("P1", "T1", RelationType.CONTAINS)
    repo.add_relation(
        NodeRelation(source_id="P2", target_id="T1", relation_type=RelationType.CONTAINS)
    )
    assert _rev(repo, "T1") > rev0


def test_rev_unchanged_by_acquiring_heartbeating_and_releasing_a_lease(
    memory_estate: DatabaseManager,
) -> None:
    db = memory_estate
    repo = NodeRepository(db)
    runtime = RuntimeRepository(db)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    take_lease(runtime, Lease(task_id="T1", agent_id="a", session_id="s", branch_name="tm/T1"), [])
    assert _rev(repo, "T1") == rev0

    assert runtime.heartbeat("T1")
    assert _rev(repo, "T1") == rev0

    runtime.release_lease("T1")
    assert _rev(repo, "T1") == rev0


def test_rev_unchanged_by_job_writes(memory_estate: DatabaseManager) -> None:
    db = memory_estate
    repo = NodeRepository(db)
    jobs = JobRepository(db)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    rev0 = _rev(repo, "T1")

    jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T1",
            repo="backend",
            target="main",
            heartbeat=datetime.now(tz=UTC),
        )
    )
    assert _rev(repo, "T1") == rev0


def test_graph_data_exposes_each_nodes_rev(memory_estate: DatabaseManager) -> None:
    db = memory_estate
    repo = NodeRepository(db)
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T renamed", status=Status.READY))

    data = read_graph(db)
    assert data.revs["T1"] == _rev(repo, "T1")
    assert data.revs["T1"] > 0


def test_audit_and_cache_dbs_keep_schema_1(memory_estate: DatabaseManager) -> None:
    db = memory_estate
    assert SCHEMA_VERSION == 1
    with db.get_ledger_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    with db.get_cache_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_an_export_never_holds_a_nodes_rev(
    estate: Path, memory_estate: DatabaseManager, tmp_path: Path
) -> None:
    repo = NodeRepository(memory_estate)
    repo.save_node(Node(id="S1", kind=NodeKind.SPEC, title="S", status=Status.READY))
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T", status=Status.READY))
    repo.save_node(Node(id="T1", kind=NodeKind.TASK, title="T renamed", status=Status.READY))
    assert _rev(repo, "T1") > 0

    export_dir = tmp_path / "export"
    res = runner.invoke(app, ["export", str(export_dir), "-C", str(estate)])

    assert res.exit_code == 0, res.output
    exported = sorted(export_dir.glob("*.json"))
    assert exported
    for f in exported:
        assert '"rev"' not in f.read_text(encoding="utf-8"), f.name
