import json
from pathlib import Path

import pytest
from import_seed import seed_import
from test_selection import Estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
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


def incident(world: Estate, a1_merge: Merge = Merge.PARENT) -> None:
    """Two specs, each holding a started task whose file the other's READY task declares."""
    for spec in ("A", "B"):
        world.add(spec, kind=NodeKind.SPEC, status=Status.READY)
    world.add(
        "A1",
        parent="A",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        merge=a1_merge,
        frontmatter=files("f"),
    )
    world.add("A2", parent="A", merge=Merge.PARENT, frontmatter=files("g"))
    world.add("B1", parent="B", merge=Merge.PARENT, frontmatter=files("f"))
    world.add(
        "B2",
        parent="B",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        merge=Merge.PARENT,
        frontmatter=files("g"),
    )


def test_base_waits_is_what_waits_on_returns(world: Estate) -> None:
    incident(world)
    snap = world.snap()
    node = snap.graph_data().nodes["B1"]

    assert base_waits(snap, node) == waits_on(snap, node) == (["A1"], [])


def test_the_two_specs_waiting_on_each_other_are_one_knot_and_each_node_names_its_cycle(
    world: Estate,
) -> None:
    incident(world)
    snap = world.snap()

    assert wait_knots(snap) == [frozenset({"A", "A2", "B", "B1"})]
    assert knot_cycle(snap, "A") == ["A", "A2", "B", "B1", "A"]
    assert knot_cycle(snap, "B1") == ["B1", "A", "A2", "B", "B1"]
    assert knot_cycle(snap, "A1") is None
    assert wait_graph(snap)["A1"] == set()


def test_a_holder_that_lands_by_itself_leaves_no_knot(world: Estate) -> None:
    incident(world, a1_merge=Merge.SPEC)
    snap = world.snap()

    assert wait_knots(snap) == []
    assert knot_cycle(snap, "B1") is None


def test_a_knot_holding_two_cycles_is_one_knot_and_each_node_takes_its_shortest(
    world: Estate,
) -> None:
    incident(world)
    world.add("A3", parent="A", merge=Merge.PARENT, frontmatter=files("g"))
    snap = world.snap()

    assert wait_knots(snap) == [frozenset({"A", "A2", "A3", "B", "B1"})]
    cycles = {n: knot_cycle(snap, n) for n in ("A", "A2", "A3", "B", "B1")}
    assert all(c is not None and c[0] == c[-1] == n for n, c in cycles.items())
    assert cycles["A3"] == ["A3", "B", "B1", "A", "A3"]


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
        if node.id == "A2":
            from taskmanager.core.lifecycle import LifecycleError

            raise LifecycleError("unreadable")
        return original(snapshot, node)

    monkeypatch.setattr("taskmanager.engine.snapshot.base_waits", unreadable)
    snap = world.snap()

    assert "A2" not in wait_graph(snap)
    assert wait_knots(snap) == []


def test_a_held_reason_of_a_node_in_a_knot_gains_the_cycle_and_others_keep_theirs(
    world: Estate,
) -> None:
    incident(world)
    snap = world.snap()
    h = knot_hash(["A", "A2", "B", "B1"])

    _, held = selection.candidates(snap, None)

    assert (
        f"B1: declared files wait on A1 to land; wait cycle {h}: B1 <- A <- A2 <- B <- B1" in held
    )
    assert with_cycle(snap, "A1", "x") == "x"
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
    seed_import(estate, _spec("A", [_task("A1", "IMPLEMENTED", "f"), _task("A2", "READY", "g")]))
    seed_import(estate, _spec("B", [_task("B1", "READY", "f"), _task("B2", "IMPLEMENTED", "g")]))
    args = ["wave", "discover", "--session", "s", "-C", str(estate)]

    payload = json.loads(runner.invoke(app, args).stdout.splitlines()[0])
    plain = runner.invoke(app, [*args, "--lines"]).stdout.splitlines()

    assert len(payload["cycles"]) == 1
    h, ids = next(iter(payload["cycles"].items()))
    assert "B1" in ids and "A2" in ids
    full = next(line for line in payload["held"] if line.startswith("B1:"))
    assert f"; wait cycle {h}: " in full
    short = next(line for line in plain if line.startswith("H B1:"))
    assert short.endswith(f"; wait cycle {h}")
    assert len(short) == len("H " + full.split("; wait cycle ")[0]) + 25
