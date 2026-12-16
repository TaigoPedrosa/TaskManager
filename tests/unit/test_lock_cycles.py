import random

import pytest
from test_selection import Estate

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lockscope import Release, Wait, released_holds
from taskmanager.core.models import NodeRelation
from taskmanager.core.status import Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.snapshot import (
    base_waits,
    closes_knot,
    net_graph,
    release_text,
    released_waits,
    wait_graph,
    wait_knots,
    waits_on,
)


def files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def hold(holder: str, key: str = "f") -> Wait:
    return Wait(holder, "hold", key)


def test_a_fix_released_blocked_on_a_node_held_behind_it_releases_the_hold_and_names_the_cycle() -> (
    None
):
    waits = {"B1": [hold("A1")], "A1": [Wait("B1", "edge")]}

    assert released_holds([frozenset({"A1", "B1"})], waits, ["B1", "A1"]) == [
        Release("B1", "A1", "f", ("B1", "A1", "B1"))
    ]


def test_two_fixes_waiting_on_each_other_release_the_waiter_first_in_the_offer_order() -> None:
    waits = {"A1": [hold("B1", "g")], "B1": [hold("A1", "f")]}
    knots = [frozenset({"A1", "B1"})]

    assert released_holds(knots, waits, ["B1", "A1"]) == [
        Release("B1", "A1", "f", ("B1", "A1", "B1"))
    ]
    assert released_holds(knots, waits, ["A1", "B1"]) == [
        Release("A1", "B1", "g", ("A1", "B1", "A1"))
    ]


def test_a_longer_cycle_is_named_from_the_waiter_through_the_holder_back() -> None:
    waits = {"A": [hold("B")], "B": [Wait("C", "edge")], "C": [Wait("A", "chain")]}

    assert released_holds([frozenset("ABC")], waits, ["A", "B", "C"]) == [
        Release("A", "B", "f", ("A", "B", "C", "A"))
    ]


def test_an_acyclic_graph_and_a_knot_without_a_hold_release_nothing() -> None:
    assert released_holds([], {"B1": [hold("A1")], "A1": []}, ["B1", "A1"]) == []
    edges = {"A1": [Wait("B1", "edge")], "B1": [Wait("A1", "chain")]}
    assert released_holds([frozenset({"A1", "B1"})], edges, ["A1", "B1"]) == []


def test_a_hold_on_a_node_the_waiter_also_waits_on_by_edge_stays() -> None:
    waits = {"B1": [hold("A1"), Wait("A1", "edge")], "A1": [Wait("B1", "edge")]}

    assert released_holds([frozenset({"A1", "B1"})], waits, ["B1", "A1"]) == []


def test_a_hold_on_no_cycle_is_skipped_for_the_next_waiter() -> None:
    waits = {"A": [hold("B"), Wait("C", "edge")], "B": [], "C": [hold("A", "g")]}

    assert released_holds([frozenset("ABC")], waits, ["A", "C", "B"]) == [
        Release("C", "A", "g", ("C", "A", "C"))
    ]


def test_each_knot_releases_one_hold() -> None:
    waits = {
        "A1": [Wait("B1", "edge")],
        "B1": [hold("A1")],
        "C1": [Wait("D1", "edge")],
        "D1": [hold("C1", "g")],
    }
    knots = [frozenset({"C1", "D1"}), frozenset({"A1", "B1"})]

    assert [r.waiter for r in released_holds(knots, waits, ["D1", "B1"])] == ["B1", "D1"]


def test_a_hold_is_kept_when_the_knot_stays_a_knot_without_it() -> None:
    waits = {
        "A": [hold("B", "f"), hold("C", "g")],
        "B": [Wait("A", "edge")],
        "C": [Wait("A", "edge")],
    }

    assert released_holds([frozenset("ABC")], waits, ["A", "B", "C"]) == []


def test_a_hold_that_leaves_the_knot_acyclic_is_released_beside_ones_that_would_not() -> None:
    waits = {
        "A": [hold("B", "f"), hold("C", "g")],
        "B": [Wait("A", "edge")],
        "C": [],
    }

    assert released_holds([frozenset("ABC")], waits, ["A", "B", "C"]) == [
        Release("A", "B", "f", ("A", "B", "A"))
    ]


def test_the_same_release_comes_from_input_in_any_order() -> None:
    waits = {
        "A": [hold("B", "k"), hold("C", "j")],
        "B": [hold("A", "k"), Wait("C", "edge")],
        "C": [],
    }
    order = ["A", "B", "C"]
    expected = released_holds([frozenset("AB")], waits, order)
    assert expected
    for seed in range(8):
        rng = random.Random(seed)
        shuffled = {n: rng.sample(ws, len(ws)) for n, ws in rng.sample(list(waits.items()), 3)}
        assert released_holds([frozenset("AB")], shuffled, order) == expected


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def incident(world: Estate) -> None:
    """One plan whose started task A1 holds f and, released blocked, depends on B1, a READY
    task declaring f."""
    world.add("S", kind=NodeKind.SPEC, status=Status.READY)
    world.add("P", kind=NodeKind.PLAN, parent="S", status=Status.READY)
    world.add("B1", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    world.add(
        "A1",
        parent="P",
        status=Status.IMPLEMENTED,
        merge=Merge.PARENT,
        depends=("B1",),
        frontmatter=files("f"),
    )


def test_two_plans_of_two_specs_sharing_a_file_hold_nothing_and_release_nothing(
    world: Estate,
) -> None:
    for spec, task, status in (("S1", "A1", Status.IMPLEMENTED), ("S2", "B1", Status.READY)):
        world.add(spec, kind=NodeKind.SPEC, status=Status.READY)
        world.add(f"{spec}-P", kind=NodeKind.PLAN, parent=spec, status=Status.READY)
        world.add(
            task, parent=f"{spec}-P", merge=Merge.PARENT, status=status, frontmatter=files("f")
        )
    world.nodes.add_relation(
        NodeRelation(source_id="A1", target_id="B1", relation_type=RelationType.DEPENDS_ON)
    )
    snap = world.snap()

    assert wait_knots(snap) == []
    assert released_waits(snap) == {}
    assert base_waits(snap, snap.graph_data().nodes["B1"]) == ([], [])


def test_the_hold_that_closes_a_cycle_leaves_waits_on_and_the_graph(world: Estate) -> None:
    incident(world)
    snap = world.snap()
    node = snap.graph_data().nodes["B1"]

    assert base_waits(snap, node)[0] == [hold("A1", "api:f")]
    assert waits_on(snap, node) == ([], [])
    assert released_waits(snap) == {"B1": Release("B1", "A1", "api:f", ("B1", "A1", "B1"))}
    assert wait_graph(snap)["B1"] == {"A1"}
    assert net_graph(snap)["B1"] == set()
    assert net_graph(snap)["A1"] == {"B1"}
    assert closes_knot(snap, node) is None
    assert release_text(released_waits(snap)["B1"]) == (
        "hold on A1 (api:f) released: wait cycle B1 -> A1 -> B1"
    )


def test_a_task_outside_the_knot_keeps_its_hold(world: Estate) -> None:
    incident(world)
    world.add("B2", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    snap = world.snap()

    assert waits_on(snap, snap.graph_data().nodes["B2"])[0] == ["A1"]
