"""Scoring reads only the snapshot already built: no per-task query, whatever the estate's size.

Statement counts, never wall time: `sqlite3.Connection.set_trace_callback` on the connections
`DatabaseManager` hands out counts each `execute()`, at 100 and 1,000 nodes.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from estate import ESTATE_PLANS, open_repo

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.heuristics import RecommendationEngine, score_every_task
from taskmanager.engine.snapshot import SnapshotBuilder

pytestmark = pytest.mark.xdist_group("perf-estate")


@contextmanager
def count_statements(db: DatabaseManager) -> Iterator[list[int]]:
    """Every statement run on `db`'s state and cache connections from here until the block
    exits, as a one-item list so the caller can read it after the `with` closes."""
    count = [0]

    def trace(_: str) -> None:
        count[0] += 1

    with db.get_state_connection() as conn:
        conn.set_trace_callback(trace)
    with db.get_cache_connection() as conn:
        conn.set_trace_callback(trace)
    try:
        yield count
    finally:
        with db.get_state_connection() as conn:
            conn.set_trace_callback(None)
        with db.get_cache_connection() as conn:
            conn.set_trace_callback(None)


def _score_every_task_statements(root: Path) -> int:
    node_repo = open_repo(root)
    db = node_repo.db
    builder = SnapshotBuilder(node_repo, RuntimeRepository(db), JobRepository(db))
    snapshot = builder.build()
    with count_statements(db) as count:
        score_every_task(snapshot)
    return count[0]


def _get_next_tasks_statements(root: Path) -> int:
    node_repo = open_repo(root)
    db = node_repo.db
    builder = SnapshotBuilder(node_repo, RuntimeRepository(db), JobRepository(db))
    engine = RecommendationEngine(node_repo, RuntimeRepository(db), builder, CacheRepository(db))
    with count_statements(db) as count:
        engine.get_next_tasks(limit=10)
    return count[0]


def test_score_every_task_issues_no_sql_statement(estate_copy: Callable[[int], Path]) -> None:
    assert _score_every_task_statements(estate_copy(100)) == 0


def test_score_every_task_issues_no_sql_statement_at_1000_nodes(
    estate_copy: Callable[[int], Path],
) -> None:
    assert _score_every_task_statements(estate_copy(1000)) == 0


def test_get_next_tasks_costs_the_same_at_100_and_1000_nodes(
    estate_copy: Callable[[int], Path],
) -> None:
    counts = {size: _get_next_tasks_statements(estate_copy(size)) for size in ESTATE_PLANS}
    assert counts[100] == counts[1000]
