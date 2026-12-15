"""A bulk read of the graph costs a fixed number of statements, whatever the estate's size.

Statement counts, never wall time: `sqlite3.Connection.set_trace_callback` on the connections
`DatabaseManager` hands out counts each `execute()`.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from estate import LARGE, SCALE, SMALL, count_statements, open_repo
from support.closing import closed_with_test

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.discovery import discover
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder

_MAX_DISPLAY_STATEMENTS = 16


def _display_statements(root: Path) -> int:
    node_repo = open_repo(root)
    db = node_repo.db
    builder = SnapshotBuilder(node_repo, RuntimeRepository(db), JobRepository(db))
    with count_statements(db) as count:
        view = DisplayView(builder, CacheRepository(db), max_age=0)
        assert view.snapshot.data is not None
        for node in view.snapshot.data.nodes.values():
            view.display(node)
    return count[0]


def _discover_statements(root: Path) -> int:
    claims = closed_with_test(Claims.open(root))
    with count_statements(claims.nodes.db) as count:
        discover(claims, specs=None, session="s1", slots=10, max_strong=10)
    return count[0]


def test_a_display_view_and_every_nodes_display_stay_within_a_fixed_statement_budget(
    seeded: Callable[..., Any],
) -> None:
    assert _display_statements(seeded(**LARGE)[0]) <= _MAX_DISPLAY_STATEMENTS


def test_a_display_view_and_wave_discover_cost_the_same_on_a_small_and_a_larger_estate(
    seeded: Callable[..., Any],
) -> None:
    roots = [seeded(**size)[0] for size in (SMALL, LARGE)]
    assert _display_statements(roots[0]) == _display_statements(roots[1])
    assert _discover_statements(roots[0]) == _discover_statements(roots[1])


@pytest.mark.scale
def test_a_display_view_and_wave_discover_cost_the_same_at_1000_nodes(
    seeded: Callable[..., Any],
) -> None:
    roots = [seeded(**size)[0] for size in (LARGE, SCALE)]
    assert _display_statements(roots[0]) == _display_statements(roots[1])
    assert _discover_statements(roots[0]) == _discover_statements(roots[1])
