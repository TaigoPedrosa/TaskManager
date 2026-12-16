"""A started task holds a task of its own plan as `overlap` and a task of another plan as nothing."""

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.snapshot import wait_graph
from taskmanager.web.estate import _blocked

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


@pytest.fixture(scope="module")
def nodes(seeded_copies: Callable[[str], Path]) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    return seed_estate.document(seeded_copies("waitcycle"))["estate"]["nodes"]


def test_the_estate_lists_an_overlap_blocker_only_for_a_holder_of_the_same_plan(
    nodes: dict[str, Any],
) -> None:
    assert nodes["A-P-2"]["blocked_by"] == [["A-P-1", "overlap"]]
    assert nodes["B-P-1"]["blocked_by"] == []


def test_the_estate_lists_the_task_an_avoided_start_would_make_wait_as_kind_closes(
    memory_estate: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = importlib.util.spec_from_file_location(
        "wait_avoid", Path(__file__).parents[1] / "unit" / "test_wait_avoid.py"
    )
    assert unit and unit.loader
    sys.path.insert(0, str(Path(__file__).parents[1] / "unit"))
    try:
        wait_avoid = importlib.util.module_from_spec(unit)
        unit.loader.exec_module(wait_avoid)
    finally:
        sys.path.remove(str(Path(__file__).parents[1] / "unit"))
    real = wait_graph
    monkeypatch.setattr(
        "taskmanager.engine.snapshot.wait_graph", lambda s: {**real(s), "A2": {"B"}}
    )
    world = wait_avoid.Estate(memory_estate)
    wait_avoid.specs(world)
    snap = world.snap()

    blocked = _blocked(snap.graph_data().nodes["A1"], SimpleNamespace(snap=snap), [])  # type: ignore[arg-type]

    assert blocked == [["B1", "closes"]]
