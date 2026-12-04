"""Scoring reads only the snapshot already built: no per-task query, whatever the estate's size.

Statement counts, never wall time: `sqlite3.Connection.set_trace_callback` on the connections
`DatabaseManager` hands out counts each `execute()`.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from estate import LARGE, SCALE, SMALL, count_statements, open_repo

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.heuristics import RecommendationEngine, score_every_task
from taskmanager.engine.snapshot import SnapshotBuilder


def _score_every_task_statements(root: Path) -> int:
    node_repo = open_repo(root)
    db = node_repo.db
    snapshot = SnapshotBuilder(node_repo, RuntimeRepository(db), JobRepository(db)).build()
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


def test_score_every_task_issues_no_sql_statement(seeded: Callable[..., Any]) -> None:
    assert _score_every_task_statements(seeded(**LARGE)[0]) == 0


def test_get_next_tasks_costs_the_same_on_a_small_and_a_larger_estate(
    seeded: Callable[..., Any],
) -> None:
    counts = [_get_next_tasks_statements(seeded(**size)[0]) for size in (SMALL, LARGE)]
    assert counts[0] == counts[1]


@pytest.mark.scale
def test_scoring_and_get_next_tasks_cost_the_same_at_1000_nodes(seeded: Callable[..., Any]) -> None:
    root = seeded(**SCALE)[0]
    small = seeded(**LARGE)[0]
    assert _score_every_task_statements(root) == 0
    assert _get_next_tasks_statements(root) == _get_next_tasks_statements(small)
