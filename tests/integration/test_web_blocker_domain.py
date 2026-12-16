"""A started task holds a task of its own plan as `overlap` and a task of another plan as nothing."""

import importlib.util
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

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
