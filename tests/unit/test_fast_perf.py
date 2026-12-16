import sqlite3
from pathlib import Path

from perf.estate import seed

from taskmanager.db.connection import DatabaseManager

_MAX_COMMITS = 5
_ROWS_PER_COMMIT = 20


def test_seeding_an_estate_commits_a_handful_of_times_however_many_rows_it_writes(
    tmp_path: Path, monkeypatch
) -> None:
    commits: list[str] = []
    real = DatabaseManager._thread_conn

    def traced(self, *args, **kwargs):
        conn: sqlite3.Connection = real(self, *args, **kwargs)
        conn.set_trace_callback(
            lambda sql: commits.append(sql) if sql.strip().upper().startswith("COMMIT") else None
        )
        return conn

    monkeypatch.setattr(DatabaseManager, "_thread_conn", traced)

    repo = seed(tmp_path, 3)

    written = list(commits)
    with repo.db.get_state_connection() as conn:
        rows = sum(
            conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("nodes", "node_sections", "node_relations")
        )

    assert 0 < len(written) <= _MAX_COMMITS, written
    assert rows >= _ROWS_PER_COMMIT * _MAX_COMMITS, rows
