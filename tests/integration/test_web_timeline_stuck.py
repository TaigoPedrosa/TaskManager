"""A node in a wait cycle has no wave: its planned steps read `stuck`, every other node's are placed."""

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
    return seed_estate.document(root, released=False)["estate"]["nodes"]


def test_a_knot_nodes_planned_steps_are_stuck_with_no_wave(tmp_path: Path) -> None:
    nodes = _nodes(tmp_path)

    for node_id in ("C-P-1", "C-P-2"):
        planned = [s for s in nodes[node_id]["sched"] if s[2] != "done"]
        assert planned
        assert all(wave is None and state == "stuck" for wave, _, state in planned)


def test_a_node_outside_a_knot_keeps_its_waves(tmp_path: Path) -> None:
    nodes = _nodes(tmp_path)

    for node_id in ("A-P-1", "B-P-2", "B-P-1"):
        assert not any(state == "stuck" for _, _, state in nodes[node_id]["sched"])
        assert all(isinstance(wave, int) for wave, _, _ in nodes[node_id]["sched"])


def test_a_container_over_a_knot_node_has_no_merge_wave_and_its_own_steps_are_stuck(
    tmp_path: Path,
) -> None:
    nodes = _nodes(tmp_path)

    for plan in ("C-P",):
        assert nodes[plan]["merge"] is None
        planned = [s for s in nodes[plan]["sched"] if s[2] != "done"]
        assert planned
        assert all(wave is None and state == "stuck" for wave, _, state in planned)


def test_a_node_waiting_on_a_knot_node_is_stuck_too(tmp_path: Path) -> None:
    nodes = _nodes(tmp_path)

    planned = [s for s in nodes["E-P-1"]["sched"] if s[2] != "done"]
    assert planned
    assert all(wave is None and state == "stuck" for wave, _, state in planned)
