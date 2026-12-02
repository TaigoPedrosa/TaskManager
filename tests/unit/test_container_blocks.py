"""A READY container whose unfinished children are all held by work outside it reads
BLOCKED_BY_TASK and names those holders, in every reader."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hold(seed: Any, node: str) -> None:
    seed.tm("decision", "add", "Hold?", "--slug", f"hold-{node.lower()}", "--option", "a|A|A",
            "--blocks", node)  # fmt: skip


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


def started_outside(seed: Any, slug: str, path: str) -> str:
    """A task in another plan that declares `path` and is implemented but not landed."""
    seed.tm("plan", "add", f"Outside {slug}", "--spec", "S1", "--slug", slug)
    node = seed.add(f"S1-{slug}", "t", "Outside", "--no-review", "--no-fix")
    seed.tm("task", "update", node, "--set", f'declared_files=["{path}"]')
    seed.implemented(node)
    hold(seed, node)
    return node


def inside(seed: Any, slug: str, path: str) -> str:
    node = seed.add("S1-P1", slug, slug, "--no-review", "--no-fix")
    seed.tm("task", "update", node, "--set", f'declared_files=["{path}"]')
    return node


def state(seed: Any, node: str) -> dict[str, Any]:
    out: dict[str, Any] = yaml.safe_load(seed.tm("task", "get", node, "--yaml").stdout)
    return out


def test_a_plan_whose_tasks_are_each_held_by_outside_work_reads_blocked_by_task(seed: Any) -> None:
    first = started_outside(seed, "O1", "a.py")
    second = started_outside(seed, "O2", "b.py")
    inside(seed, "one", "a.py")
    inside(seed, "two", "b.py")

    got = state(seed, "S1-P1")
    node = seed.build()["S1-P1"]

    assert got["state"] == "BLOCKED_BY_TASK"
    assert sorted(got["blocked_by"]) == sorted([first, second])
    assert node["state"] == "BLOCKED_BY_TASK"
    assert sorted(node["blocked_by"]) == sorted([[first, "children"], [second, "children"]])


def test_a_plan_with_one_claimable_task_stays_ready(seed: Any) -> None:
    started_outside(seed, "O1", "a.py")
    inside(seed, "held", "a.py")
    inside(seed, "free", "free.py")

    assert state(seed, "S1-P1")["state"] == "READY"
    assert seed.build()["S1-P1"]["state"] == "READY"


def test_a_plan_whose_tasks_are_held_only_by_siblings_stays_ready(seed: Any) -> None:
    first = inside(seed, "one", "a.py")
    inside(seed, "two", "a.py")
    seed.implemented(first)
    hold(seed, first)

    assert state(seed, "S1-P1")["blocked_by"] == []
    assert seed.build()["S1-P1"]["state"] != "BLOCKED_BY_TASK"


def test_wave_discover_holds_the_blocked_plan_by_its_outside_holders(seed: Any) -> None:
    first = started_outside(seed, "O1", "a.py")
    inside(seed, "one", "a.py")

    out = seed.tm("wave", "discover", "--spec", "S1", "--session", "s", "--slots", "5",
                  "--max-strong", "2", "--lines").stdout  # fmt: skip

    assert any("S1-P1" in line and first in line for line in out.splitlines() if line[0] == "H")


def test_a_landed_task_does_not_lift_the_hold_on_the_plan(seed: Any) -> None:
    first = started_outside(seed, "O1", "a.py")
    inside(seed, "held", "a.py")
    done = inside(seed, "done", "done.py")
    seed.implemented(done)
    seed.land(done)

    assert state(seed, "S1-P1")["blocked_by"] == [first]


def test_a_task_waiting_on_a_held_sibling_names_only_the_outside_holder(seed: Any) -> None:
    first = started_outside(seed, "O1", "a.py")
    held = inside(seed, "held", "a.py")
    after = inside(seed, "after", "after.py")
    seed.tm("task", "depends", after, "--add", held)

    assert state(seed, "S1-P1")["blocked_by"] == [first]
