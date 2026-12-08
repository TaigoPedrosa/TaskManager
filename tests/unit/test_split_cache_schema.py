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
    "verify_runs": ["repo", "commit_sha", "row_key", "seconds"],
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
