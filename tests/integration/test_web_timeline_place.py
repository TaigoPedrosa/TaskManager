"""The timeline places a file waiter after the landing of the started task that holds its file."""

import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def _nodes(root: Path) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    seed_estate.seed(root, "waitcycle")
    return seed_estate.document(root)["estate"]["nodes"]


def _merge_wave(node: dict[str, Any]) -> int:
    return max(wave for wave, step, _ in node["sched"] if step == "merge")


def _first_wave(node: dict[str, Any]) -> int:
    return min(wave for wave, step, state in node["sched"] if state == "planned")


def test_a_file_waiter_is_placed_after_the_merge_of_the_started_task_that_holds_its_file(
    tmp_path: Path,
) -> None:
    nodes = _nodes(tmp_path)

    assert nodes["A-P-2"]["blocked_by"] == [["A-P-1", "overlap"]]
    assert _first_wave(nodes["A-P-2"]) > _merge_wave(nodes["A-P-1"])
