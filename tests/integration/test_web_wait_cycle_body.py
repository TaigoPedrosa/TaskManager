"""A node's body carries the wait cycle it sits in, and nothing outside one."""

import importlib.util
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


@pytest.fixture(scope="module")
def bodies(seeded_copies: Callable[[str], Path]) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    return seed_estate.document(seeded_copies("waitcycle"))["bodies"]


def test_the_body_lists_the_wait_cycle_of_a_node_in_a_knot_and_null_outside_it(
    bodies: dict[str, Any],
) -> None:
    cycle = bodies["C-P-2"]["wait_cycle"]
    assert cycle[0] == cycle[-1] == "C-P-2"
    assert set(cycle) >= {"C-P-1", "C-P-2"}
    assert bodies["C-P-1"]["wait_cycle"][0] == "C-P-1"
    assert bodies["A-P-1"]["wait_cycle"] is None
    assert bodies["B-P-2"]["wait_cycle"] is None
    assert bodies["B-P-1"]["wait_cycle"] is None
