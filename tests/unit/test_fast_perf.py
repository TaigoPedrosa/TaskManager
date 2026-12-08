import sqlite3
from pathlib import Path

from perf.estate import seed

from taskmanager.db.connection import DatabaseManager

_MAX_COMMITS = 5


def test_seeding_an_estate_commits_a_handful_of_times_not_once_per_row(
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

    seed(tmp_path, 111)

    assert 0 < len(commits) <= _MAX_COMMITS, commits
