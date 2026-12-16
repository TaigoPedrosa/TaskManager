"""A node in a wait cycle has no wave: its planned steps read `stuck`, every other node's are placed."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest


def _nodes(built_variant: Callable[[str], Path]) -> dict[str, Any]:
    document = json.loads((built_variant("waitcycle") / "seed.json").read_text())
    return document["estate"]["nodes"]


@pytest.fixture(scope="module")
def nodes(built_variant: Callable[[str], Path]) -> dict[str, Any]:
    return _nodes(built_variant)


def test_a_knot_nodes_planned_steps_are_stuck_with_no_wave(nodes: dict[str, Any]) -> None:
    for node_id in ("C-P-1", "C-P-2"):
        planned = [s for s in nodes[node_id]["sched"] if s[2] != "done"]
        assert planned
        assert all(wave is None and state == "stuck" for wave, _, state in planned)


def test_a_node_outside_a_knot_keeps_its_waves(nodes: dict[str, Any]) -> None:
    for node_id in ("A-P-1", "B-P-2", "B-P-1"):
        assert not any(state == "stuck" for _, _, state in nodes[node_id]["sched"])
        assert all(isinstance(wave, int) for wave, _, _ in nodes[node_id]["sched"])


def test_a_container_over_a_knot_node_has_no_merge_wave_and_its_own_steps_are_stuck(
    nodes: dict[str, Any],
) -> None:
    for plan in ("C-P",):
        assert nodes[plan]["merge"] is None
        planned = [s for s in nodes[plan]["sched"] if s[2] != "done"]
        assert planned
        assert all(wave is None and state == "stuck" for wave, _, state in planned)


def test_a_node_waiting_on_a_knot_node_is_stuck_too(nodes: dict[str, Any]) -> None:
    planned = [s for s in nodes["E-P-1"]["sched"] if s[2] != "done"]
    assert planned
    assert all(wave is None and state == "stuck" for wave, _, state in planned)
