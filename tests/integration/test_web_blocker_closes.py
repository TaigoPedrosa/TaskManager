"""A start that would close a wait cycle reads in the estate document as a `closes` blocker."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def test_the_estate_lists_the_task_an_avoided_start_would_make_wait_as_kind_closes(
    tmp_path: Path,
) -> None:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    seed_estate.seed(tmp_path, "waitcycle")

    nodes = seed_estate.document(tmp_path)["estate"]["nodes"]

    assert nodes["B-P-2"]["blocked_by"] == [["A-P-2", "closes"]]
    assert nodes["B-P-1"]["blocked_by"] == [["A-P-1", "overlap"]]
