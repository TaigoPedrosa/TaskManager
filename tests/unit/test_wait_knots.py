import json
from pathlib import Path

import pytest
from import_seed import seed_import
from test_selection import Estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lockscope import Wait
from taskmanager.core.models import NodeRelation
from taskmanager.core.status import Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.snapshot import (
    base_waits,
    knot_cycle,
    knot_hash,
    wait_graph,
    wait_knots,
    waits_on,
    with_cycle,
)

runner = CliRunner()


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def incident(world: Estate, a1_merge: Merge = Merge.PARENT, *, released: bool = True) -> None:
    """One plan whose started task A1 holds file f and, released blocked, depends on B1, a READY
    task declaring f: each waits on the other."""
    world.add("S", kind=NodeKind.SPEC, status=Status.READY)
    world.add("P", kind=NodeKind.PLAN, parent="S", status=Status.READY)
    world.add("B1", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    world.add(
        "A1",
        parent="P",
        status=Status.IMPLEMENTED,
        merge=a1_merge,
        depends=("B1",) if released else (),
        frontmatter=files("f"),
    )


def test_waits_on_is_base_waits_without_the_hold_a_cycle_releases(world: Estate) -> None:
    incident(world)
    snap = world.snap()
    node = snap.graph_data().nodes["B1"]

    assert base_waits(snap, node) == ([Wait("A1", "hold", "api:f")], [])
    assert waits_on(snap, node) == ([], [])


def test_a_task_and_its_holder_waiting_on_each_other_are_one_knot_and_each_names_its_cycle(
    world: Estate,
) -> None:
    incident(world)
    snap = world.snap()

    assert wait_knots(snap) == [frozenset({"A1", "B1"})]
    assert knot_cycle(snap, "A1") == ["A1", "B1", "A1"]
    assert knot_cycle(snap, "B1") == ["B1", "A1", "B1"]
    assert knot_cycle(snap, "P") is None


def test_a_holder_that_lands_by_itself_holds_no_task_of_the_plan(world: Estate) -> None:
    incident(world, a1_merge=Merge.SPEC, released=False)
    snap = world.snap()

    assert wait_knots(snap) == []
    assert knot_cycle(snap, "B1") is None
    assert wait_graph(snap)["B1"] == set()


def test_a_holder_in_another_plan_holds_nothing(world: Estate) -> None:
    incident(world)
    world.add("Q", kind=NodeKind.PLAN, parent="S", status=Status.READY)
    world.add("C1", parent="Q", merge=Merge.PARENT, frontmatter=files("f"))
    snap = world.snap()

    assert base_waits(snap, snap.graph_data().nodes["C1"]) == ([], [])
    assert "C1" not in {n for knot in wait_knots(snap) for n in knot}


def test_a_knot_holding_two_cycles_is_one_knot_and_each_node_takes_its_own_through_the_holder(
    world: Estate,
) -> None:
    incident(world)
    world.add("A3", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    world.nodes.add_relation(
        NodeRelation(source_id="A1", target_id="A3", relation_type=RelationType.DEPENDS_ON)
    )
    snap = world.snap()

    assert wait_knots(snap) == [frozenset({"A1", "A3", "B1"})]
    assert knot_cycle(snap, "A3") == ["A3", "A1", "A3"]
    assert knot_cycle(snap, "B1") == ["B1", "A1", "B1"]


def test_the_graph_is_built_once_per_snapshot(
    world: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    incident(world)
    snap = world.snap()
    wait_knots(snap)
    calls: list[str] = []
    monkeypatch.setattr(
        "taskmanager.engine.snapshot.base_waits", lambda *a: calls.append("built") or ([], [])
    )

    wait_knots(snap)
    knot_cycle(snap, "A")
    wait_graph(snap)

    assert calls == []


def test_a_node_the_lifecycle_cannot_read_is_left_out_of_the_graph(
    world: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    incident(world)
    original = base_waits

    def unreadable(snapshot, node):  # type: ignore[no-untyped-def]
        if node.id == "A1":
            from taskmanager.core.lifecycle import LifecycleError

            raise LifecycleError("unreadable")
        return original(snapshot, node)

    monkeypatch.setattr("taskmanager.engine.snapshot.base_waits", unreadable)
    snap = world.snap()

    assert "A1" not in wait_graph(snap)
    assert wait_knots(snap) == []


def test_a_held_reason_of_a_node_in_a_knot_gains_the_cycle_and_others_keep_theirs(
    world: Estate,
) -> None:
    incident(world)
    snap = world.snap()
    h = knot_hash(["A1", "B1"])

    _, held = selection.candidates(snap, None)

    assert not any(line.startswith("B1:") for line in held)
    assert f"A1: waits on B1; wait cycle {h}: A1 <- B1 <- A1" in held
    assert with_cycle(snap, "P", "x") == "x"
    assert with_cycle(snap, "B1", f"x; wait cycle {h}: y") == f"x; wait cycle {h}: y"


def test_the_knot_hash_is_twelve_digits_of_the_sorted_ids() -> None:
    assert knot_hash(["b", "a"]) == knot_hash(["a", "b"])
    assert len(knot_hash(["a", "b"])) == 12


def _task(task_id: str, status: str, *paths: str) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "status": status,
        "frontmatter": {"declared_files": list(paths)},
    }


def _spec(spec_id: str, tasks: list[dict[str, object]]) -> dict[str, object]:
    return {
        "spec": {"id": spec_id, "title": spec_id},
        "plans": [{"id": f"{spec_id}-P", "title": f"{spec_id}-P", "tasks": tasks}],
    }


def test_discovery_names_the_cycle_in_held_lines_the_payload_and_a_hash_only_in_lines(
    estate: Path,
) -> None:
    holder = _task("A1", "IMPLEMENTED", "f")
    holder["depends_on"] = ["B1"]
    seed_import(estate, _spec("A", [holder, _task("B1", "READY", "f")]))
    args = ["wave", "discover", "--session", "s", "-C", str(estate)]

    payload = json.loads(runner.invoke(app, args).stdout.splitlines()[0])
    plain = runner.invoke(app, [*args, "--lines"]).stdout.splitlines()

    assert len(payload["cycles"]) == 1
    h, ids = next(iter(payload["cycles"].items()))
    assert sorted(ids) == ["A1", "B1"]
    full = next(line for line in payload["held"] if line.startswith("B1:"))
    assert f"; wait cycle {h}: " in full
    short = next(line for line in plain if line.startswith("H B1:"))
    assert short.endswith(f"; wait cycle {h}")
    assert short.startswith("H B1: ") and ": " not in short.split("; wait cycle ")[1]
