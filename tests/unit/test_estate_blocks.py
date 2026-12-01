"""The estate document's `state` and `blocked_by`, and the waves that wait for them, over estates
written through the CLI."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", value)
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", value)
    module = load()
    s = module.Seed(tmp_path)
    module.base(s, review=False)
    s.build = lambda: module.document(tmp_path)["estate"]["nodes"]
    return s


def hold(seed: Any, node: str) -> None:
    """An open decision keeps `simulate` from scheduling the node's later steps, so the waves of
    what waits on it come from the estate's own placement."""
    seed.tm("decision", "add", "Hold?", "--slug", f"hold-{node.lower()}", "--option", "a|A|A",
            "--blocks", node)  # fmt: skip


def first_planned(node: dict[str, Any], step: str) -> int:
    return next(wave for wave, name, state in node["sched"] if name == step and state == "planned")


def test_a_task_under_a_plan_blocked_by_an_unlanded_spec_waits_for_the_spec_merge(
    seed: Any,
) -> None:
    seed.tm("spec", "add", "Other", "--slug", "O1", "--no-review", "--no-fix")
    seed.tm("plan", "add", "Other plan", "--spec", "O1", "--slug", "P1")
    other = seed.add("O1-P1", "t", "Other task", "--no-review", "--no-fix")
    seed.implemented(other)
    seed.land(other)
    hold(seed, "O1")
    seed.tm("task", "depends", "S1-P1", "--add", "O1")
    waiting = seed.add("S1-P1", "waiting", "Waits", "--no-review", "--no-fix")

    nodes = seed.build()

    assert nodes[other]["status"] == "COMPLETED"
    assert nodes["O1"]["status"] != "COMPLETED"
    assert nodes[waiting]["state"] == "BLOCKED_BY_TASK"
    assert nodes[waiting]["blocked_by"] == [["O1", "inherited"]]
    assert nodes["S1-P1"]["blocked_by"] == [["O1", "edge"]]
    assert first_planned(nodes[waiting], "implement") > first_planned(nodes["O1"], "merge")


def test_a_task_sharing_a_declared_file_with_an_unlanded_task_waits_for_its_merge(
    seed: Any,
) -> None:
    holder = seed.add("S1-P1", "holder", "Holds", "--no-review", "--no-fix")
    overlap = seed.add("S1-P1", "overlap", "Overlaps", "--no-review", "--no-fix")
    for node in (holder, overlap):
        seed.tm("task", "update", node, "--set", 'declared_files=["shared.py"]')
    seed.implemented(holder)
    hold(seed, holder)

    nodes = seed.build()

    assert nodes[overlap]["blocked_by"] == [[holder, "overlap"]]
    assert nodes[overlap]["state"] == "BLOCKED_BY_TASK"
    assert nodes[holder]["blocked_by"] == []
    assert first_planned(nodes[overlap], "implement") > first_planned(nodes[holder], "merge")


def test_a_wait_that_would_close_a_cycle_is_left_out(seed: Any) -> None:
    holder = seed.add("S1-P1", "holder", "Holds", "--no-review", "--no-fix")
    overlap = seed.add("S1-P1", "overlap", "Overlaps", "--no-review", "--no-fix")
    for node in (holder, overlap):
        seed.tm("task", "update", node, "--set", 'declared_files=["shared.py"]')
    seed.claim(holder)
    seed.tm("task", "depends", holder, "--add", overlap)

    nodes = seed.build()

    assert nodes[overlap]["blocked_by"] == [[holder, "overlap"]]
    assert nodes[holder]["blocked_by"] == [[overlap, "edge"]]
    for node in (holder, overlap):
        assert all(wave > 0 for wave, _, _ in nodes[node]["sched"])
