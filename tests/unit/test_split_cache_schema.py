import sqlite3
from contextlib import closing

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager

EXPECTED_CACHE_COLUMNS = {
    "gate_baselines": [
        "repo",
        "target_sha",
        "template_hash",
        "exit_code",
        "failing_json",
        "tail",
        "created_at",
        "tests_ran",
    ],
    "condition_results": ["node_id", "idx", "command_hash", "exit_code", "checked_at"],
    "verify_passes": ["repo", "tree_sha", "row_key", "seconds"],
    "gate_runs": [
        "repo",
        "tree_sha",
        "template_hash",
        "which",
        "exit_code",
        "seconds",
        "tests_ran",
        "slowest_json",
        "ran_at",
    ],
}


def test_the_cache_database_tm_init_creates_keeps_its_tables_and_columns(
    memory_estate: DatabaseManager,
) -> None:
    with memory_estate.get_cache_connection() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        columns = {
            table: [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            for table in tables
        }
    assert {
        t: c for t, c in columns.items() if t in EXPECTED_CACHE_COLUMNS
    } == EXPECTED_CACHE_COLUMNS
    assert "verify_runs" not in tables


def cache_tables(db: DatabaseManager) -> set[str]:
    with closing(sqlite3.connect(db.cache_db)) as conn:
        return {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }


def holding_verify_runs(db: DatabaseManager) -> None:
    with closing(sqlite3.connect(db.cache_db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS verify_runs (repo TEXT, commit_sha TEXT, row_key TEXT)"
        )


def test_a_cache_database_holding_verify_runs_loses_it_on_first_use(
    memory_estate: DatabaseManager,
) -> None:
    holding_verify_runs(memory_estate)
    assert CacheRepository(memory_estate).get_verify_pass(".", "t" * 40, "row") is None
    assert "verify_runs" not in cache_tables(memory_estate)

    holding_verify_runs(memory_estate)
    CacheRepository(memory_estate).put_verify_pass(".", "t" * 40, "row", 1.5)
    assert "verify_runs" not in cache_tables(memory_estate)
    assert "verify_passes" in cache_tables(memory_estate)
