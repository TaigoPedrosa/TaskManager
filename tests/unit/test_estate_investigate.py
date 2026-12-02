"""`build_estate` over the `full` seed: the investigations a failed node owes and runs."""

import importlib.util
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


@pytest.fixture(scope="module")
def nodes(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path_factory.mktemp("full")
    module.seed(root, "full")
    doc: dict[str, Any] = module.document(root)
    return doc["estate"]["nodes"]


def test_a_failed_node_owing_an_investigation_plans_the_step(nodes: dict[str, Any]) -> None:
    node = nodes["S1-P1-owed"]

    assert node["status"] == "FAILED"
    assert node["resume_at"] == "READY"
    assert node["investigations"] == 0
    assert ["investigate", "planned"] in [s[1:] for s in node["sched"]]


def test_an_investigating_node_shows_a_live_investigate_step(nodes: dict[str, Any]) -> None:
    node = nodes["S1-P1-investigating"]

    assert node["status"] == "INVESTIGATING"
    assert node["investigations"] == 1
    assert [s[1:] for s in node["sched"] if s[1] == "investigate"] == [["investigate", "running"]]


def test_a_node_that_spent_its_investigation_owes_none(nodes: dict[str, Any]) -> None:
    node = nodes["S1-P1-failing"]

    assert node["investigations"] == 1
    assert node["resume_at"] is None
    assert ["investigate", "planned"] not in [s[1:] for s in node["sched"]]
