import json
import re
import sqlite3
import sys
from collections.abc import Iterator
from enum import StrEnum
from pathlib import Path

import pytest

from taskmanager.core.enums import LockType
from taskmanager.core.status import (
    ConditionStage,
    DecisionStatus,
    FindingSource,
    FindingState,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Ruling,
    Severity,
    Status,
)
from taskmanager.db import state_registry, state_steps
from taskmanager.db.connection import StateSchemaTooNew, StateSchemaTooOld, check_state_schema
from taskmanager.db.schema import FROZEN_STATE_VERSION, REGISTRY_SENTINEL
from taskmanager.db.state_registry import (
    RebuildDropsColumn,
    Step,
    StepModuleError,
    applied_names,
    applied_through,
    number_clashes,
    rebuild_table,
    steps,
)
from taskmanager.db.state_steps.baseline import BASELINE_SQL

# Each column whose CHECK lists an enum's values, with the enum it lists.
ENUM_CHECKS: list[tuple[str, str, type[StrEnum]]] = [
    ("nodes", "outcome", Outcome),
    ("nodes", "fix_for", Outcome),
    ("nodes", "merge", Merge),
    ("node_relations", "stage", ConditionStage),
    ("node_conditions", "stage", ConditionStage),
    ("node_findings", "source", FindingSource),
    ("node_findings", "severity", Severity),
    ("node_findings", "state", FindingState),
    ("node_findings", "ruling", Ruling),
    ("jobs", "kind", JobKind),
    ("jobs", "state", JobState),
    ("file_locks", "lock_type", LockType),
]


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(":memory:")
    try:
        yield db
    finally:
        db.close()


def schema_of(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return db.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name"
    ).fetchall()


def listed(sql: str, column: str) -> list[list[str]]:
    """The values of each `<column> IN (...)` list in `sql`, in order."""
    return [
        re.findall(r"'([^']*)'", values)
        for values in re.findall(rf"\b{column} IN \(([^)]*)\)", sql)
    ]


def table_sql(db: sqlite3.Connection, table: str) -> str:
    sql: str = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()[0]
    return sql


def step(name: str, kind: state_registry.Kind = "add") -> Step:
    return Step(name, kind, lambda _: None, None)


def test_every_step_is_named_by_its_number_and_exports_its_kind_apply_and_legacy_version() -> None:
    found = steps()

    assert found
    assert len({s.name for s in found}) == len(found)
    for s in found:
        assert re.fullmatch(r"\d{4}_[a-z0-9_]+", s.name)
        assert s.kind in ("add", "rebuild", "rewrite")
        assert callable(s.apply)
        assert s.legacy_version is None or s.legacy_version > FROZEN_STATE_VERSION
    assert [(s.number, s.name) for s in found] == sorted((s.number, s.name) for s in found)


@pytest.mark.parametrize(
    ("stem", "source", "refusal"),
    [
        ("0001_no_kind", "LEGACY_VERSION = None\ndef apply(conn): pass\n", "exports no KIND"),
        ("0001_no_apply", "KIND = 'add'\nLEGACY_VERSION = None\n", "exports no apply"),
        ("0001_no_legacy", "KIND = 'add'\ndef apply(conn): pass\n", "exports no LEGACY_VERSION"),
        (
            "0001_bad_kind",
            "KIND = 'drop'\nLEGACY_VERSION = None\ndef apply(conn): pass\n",
            "has KIND 'drop'",
        ),
        ("unnumbered", "", "is not named <NNNN>_<slug>"),
    ],
)
def test_a_step_module_that_breaks_the_contract_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stem: str, source: str, refusal: str
) -> None:
    (tmp_path / f"{stem}.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(state_steps, "__path__", [str(tmp_path)])
    monkeypatch.delitem(sys.modules, f"{state_steps.__name__}.{stem}", raising=False)
    state_registry.steps.cache_clear()
    try:
        with pytest.raises(StepModuleError, match=re.escape(f"{stem} {refusal}")):
            steps()
    finally:
        sys.modules.pop(f"{state_steps.__name__}.{stem}", None)
        state_registry.steps.cache_clear()


def test_no_rebuild_or_rewrite_step_shares_its_number() -> None:
    assert number_clashes(steps()) == []


def test_a_rebuild_sharing_its_number_is_told_the_git_mv_past_every_step() -> None:
    found = [
        step("0003_lock_rows", "rebuild"),
        step("0003_job_notes"),
        step("0004_more"),
        step("0005_kind_values", "rewrite"),
    ]

    assert number_clashes(found) == [
        (
            "rebuild step 0003_lock_rows shares its number with 0003_job_notes: if it is yours, "
            "`git mv src/taskmanager/db/state_steps/0003_lock_rows.py "
            "src/taskmanager/db/state_steps/0006_lock_rows.py`"
        )
    ]


def test_add_steps_sharing_a_number_build_the_same_schema_in_either_order(
    conn: sqlite3.Connection,
) -> None:
    state_registry.create(conn)
    groups: dict[int, list[Step]] = {}
    for s in steps():
        groups.setdefault(s.number, []).append(s)
    swapped = sqlite3.connect(":memory:")
    try:
        state_registry.run_script(swapped, BASELINE_SQL)
        swapped.execute(state_registry.APPLIED_TABLE_SQL)
        for number in sorted(groups):
            group = groups[number]
            ordered = group[::-1] if all(s.kind == "add" for s in group) else group
            for s in ordered:
                state_registry.apply(swapped, s)

        assert schema_of(swapped) == schema_of(conn)
    finally:
        swapped.close()


def test_every_enum_check_in_a_fresh_schema_lists_its_enum(conn: sqlite3.Connection) -> None:
    state_registry.create(conn)

    for table, column, enum in ENUM_CHECKS:
        assert listed(table_sql(conn, table), column) == [[m.value for m in enum]], (table, column)
    assert listed(table_sql(conn, "nodes"), "status") == [
        [m.value for m in DecisionStatus],
        [m.value for m in Status],
    ]


def test_a_fresh_database_is_the_baseline_with_every_step_applied_and_recorded(
    conn: sqlite3.Connection,
) -> None:
    state_registry.create(conn)

    assert applied_names(conn) == {s.name for s in steps()}
    assert all(applied_through(conn, s.name) for s in steps())
    assert conn.execute("PRAGMA user_version").fetchone()[0] == REGISTRY_SENTINEL
    assert state_registry.missing(conn) == []
    assert state_registry.unknown(conn) == []


def test_applied_through_needs_the_step_and_every_step_before_it(
    conn: sqlite3.Connection,
) -> None:
    first, second = steps()[0], steps()[1]
    state_registry.create(conn)
    conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (first.name,))

    assert not applied_through(conn, first.name)
    assert not applied_through(conn, second.name)
    assert [s.name for s in state_registry.missing(conn)] == [first.name]
    with pytest.raises(StepModuleError, match="no state step is named 9999_nothing"):
        applied_through(conn, "9999_nothing")


def test_a_database_before_the_registry_has_applied_no_step(conn: sqlite3.Connection) -> None:
    state_registry.run_script(conn, BASELINE_SQL)

    assert applied_names(conn) == set()
    assert not applied_through(conn, steps()[0].name)


@pytest.mark.parametrize(
    "version", range(FROZEN_STATE_VERSION, state_registry.newest_legacy_version() + 1)
)
def test_seeding_marks_exactly_the_steps_the_pre_registry_schema_held(
    conn: sqlite3.Connection, version: int
) -> None:
    state_registry.seed(conn, version)

    assert applied_names(conn) == {
        s.name for s in steps() if s.legacy_version is not None and s.legacy_version <= version
    }
    assert conn.execute("PRAGMA user_version").fetchone()[0] == REGISTRY_SENTINEL


def test_the_converted_legacy_steps_seed_at_their_versions(conn: sqlite3.Connection) -> None:
    state_registry.seed(conn, 24)

    assert applied_names(conn) == {"0001_result_timing"}


def _pre_registry_check(conn: sqlite3.Connection, own_version: int) -> None:
    """What a pre-registry tm at schema `own_version` ran on every open: 0.3.30's
    `check_state_schema`."""
    found: int = conn.execute("PRAGMA user_version").fetchone()[0]
    if found > own_version:
        raise RuntimeError(f"state.db is schema {found}, newer than this tm ({own_version})")


@pytest.mark.parametrize(
    "own_version", range(FROZEN_STATE_VERSION, state_registry.newest_legacy_version() + 1)
)
def test_a_pre_registry_tm_refuses_a_registry_database_as_too_new(
    conn: sqlite3.Connection, own_version: int
) -> None:
    state_registry.create(conn)

    with pytest.raises(RuntimeError, match="newer than this tm"):
        _pre_registry_check(conn, own_version)


def test_a_database_lacking_a_known_step_is_told_to_run_tm_db_migrate(
    tmp_path: Path,
) -> None:
    db = sqlite3.connect(tmp_path / "state.db")
    try:
        state_registry.create(db)
        last = steps()[-1].name
        db.execute("DELETE FROM state_steps_applied WHERE name = ?", (last,))

        with pytest.raises(StateSchemaTooOld) as refused:
            check_state_schema(db)
    finally:
        db.close()
    assert f"lacks the state steps {last}; run `tm db migrate`" in str(refused.value)


def test_a_database_holding_unknown_steps_is_too_new_naming_each(
    conn: sqlite3.Connection,
) -> None:
    state_registry.create(conn)
    conn.executemany(
        "INSERT INTO state_steps_applied (name, applied_at) VALUES (?, 'now')",
        [("9998_from_a_newer_tm",), ("9999_and_another",)],
    )

    with pytest.raises(StateSchemaTooNew) as refused:
        check_state_schema(conn)

    assert str(refused.value) == (
        "state.db holds state steps this tm does not know: 9998_from_a_newer_tm, "
        "9999_and_another: upgrade tm"
    )


def test_rebuild_table_refuses_a_body_that_drops_a_column_and_changes_nothing(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("CREATE TABLE locks (path TEXT PRIMARY KEY, holder TEXT, scope TEXT)")
    conn.execute("INSERT INTO locks VALUES ('a.py', 'T1', '')")
    before = schema_of(conn)

    with pytest.raises(RebuildDropsColumn, match="rebuilding locks would drop scope"):
        rebuild_table(conn, "locks", "path TEXT PRIMARY KEY, holder TEXT")

    assert schema_of(conn) == before
    assert conn.execute("SELECT * FROM locks").fetchall() == [("a.py", "T1", "")]


def test_rebuild_table_keeps_every_row_and_rowid_and_fills_new_values(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("CREATE TABLE locks (path TEXT PRIMARY KEY, kind TEXT)")
    conn.execute("INSERT INTO locks (rowid, path, kind) VALUES (7, 'a.py', 'write')")

    rebuild_table(
        conn,
        "locks",
        "path TEXT PRIMARY KEY, kind TEXT CHECK (kind IN ('exclusive')), domain TEXT",
        {"kind": "'exclusive'", "domain": "'main'"},
    )

    assert conn.execute("SELECT rowid, * FROM locks").fetchall() == [
        (7, "a.py", "exclusive", "main")
    ]
    assert table_sql(conn, "locks").startswith('CREATE TABLE "locks" (')


def test_rebuild_table_stores_a_new_value_for_an_integer_key_over_its_rowid(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, row_key TEXT)")
    conn.execute("INSERT INTO results VALUES (4, 'k')")

    rebuild_table(
        conn, "results", "id INTEGER PRIMARY KEY, row_key TEXT, seconds REAL", {"id": "id + 100"}
    )

    assert conn.execute("SELECT rowid, * FROM results").fetchall() == [(104, 104, "k", None)]


def test_the_declared_files_rewrite_turns_a_string_and_a_files_value_into_lists(
    conn: sqlite3.Connection,
) -> None:
    rewrite = next(s for s in steps() if s.name.endswith("_declared_files_lists"))
    state_registry.run_script(conn, BASELINE_SQL)
    stored = {
        "STRING": {"declared_files": "src/a.py", "land_on": "main"},
        "FILES": {"files": ["docs/g.md", "src/a.py"]},
        "BOTH": {"declared_files": ["src/a.py"], "files": "src/a.py"},
        "LIST": {"declared_files": ["src/a.py"]},
        "NONE": {},
    }
    for node_id, frontmatter in stored.items():
        conn.execute(
            "INSERT INTO nodes (id, kind, title, frontmatter_json) VALUES (?, 'task', ?, ?)",
            (node_id, node_id, json.dumps(frontmatter)),
        )
        conn.execute(
            "INSERT INTO nodes_fts (node_id, title, frontmatter_text, content_text) "
            "VALUES (?, ?, ?, '')",
            (node_id, node_id, json.dumps(frontmatter)),
        )

    rewrite.apply(conn)

    expected = {
        "STRING": {"declared_files": ["src/a.py"], "land_on": "main"},
        "FILES": {"declared_files": ["docs/g.md", "src/a.py"]},
        "BOTH": {"declared_files": ["src/a.py"]},
        "LIST": {"declared_files": ["src/a.py"]},
        "NONE": {},
    }
    assert rewrite.kind == "rewrite"
    for table, key, column in (
        ("nodes", "id", "frontmatter_json"),
        ("nodes_fts", "node_id", "frontmatter_text"),
    ):
        found = conn.execute(f"SELECT {key}, {column} FROM {table}").fetchall()
        assert {node_id: json.loads(raw) for node_id, raw in found} == expected, table
