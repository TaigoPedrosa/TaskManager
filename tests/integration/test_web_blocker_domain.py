"""A started task holds a task of its own plan as `overlap` and a task of another plan as nothing."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def test_the_estate_lists_an_overlap_blocker_only_for_a_holder_of_the_same_plan(
    tmp_path: Path,
) -> None:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    seed_estate.seed(tmp_path, "waitcycle")

    nodes = seed_estate.document(tmp_path)["estate"]["nodes"]

    assert nodes["A-P-2"]["blocked_by"] == [["A-P-1", "overlap"]]
    assert nodes["B-P-1"]["blocked_by"] == []
