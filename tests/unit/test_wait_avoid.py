import pytest
from test_selection import MIGRATION, Estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.lockscope import Release, Wait
from taskmanager.core.status import Action, Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.discovery import _proposed
from taskmanager.engine.snapshot import base_waits, closes_knot, wait_graph, waits_on
from taskmanager.engine.stepgraph import Snapshot

CYCLE = "starting it closes a wait cycle: B1 <- A <- A2 <- B <- B1"


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def specs(world: Estate, a1_merge: Merge = Merge.PARENT, a3_priority: int = 50) -> None:
    """Two specs on one target. A1 and B1 write migrations, so starting A1 makes B1 wait on A's
    landing; B2 has started."""
    for spec in ("A", "B"):
        world.add(spec, kind=NodeKind.SPEC, status=Status.READY)
    world.add("A1", parent="A", merge=a1_merge, frontmatter=files(*MIGRATION))
    world.add("A2", parent="A", merge=Merge.PARENT, frontmatter=files("g"))
    world.add("A3", parent="A", merge=Merge.PARENT, priority=a3_priority, frontmatter=files("x"))
    world.add(
        "B1",
        parent="B",
        merge=Merge.PARENT,
        frontmatter=files("api/migrations/versions/002_more.py"),
    )
    world.add(
        "B2",
        parent="B",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        merge=Merge.PARENT,
        frontmatter=files("g"),
    )


@pytest.fixture
def a2_waits_on_b(monkeypatch: pytest.MonkeyPatch) -> None:
    """The link a started holder of g would give A2 in the wait graph, which a file hold in one
    lock domain never forms across two specs."""
    real = wait_graph

    def graph(snapshot: Snapshot) -> dict[str, set[str]]:
        return {**real(snapshot), "A2": {"B"}}

    monkeypatch.setattr("taskmanager.engine.snapshot.wait_graph", graph)


def test_a_start_that_would_close_a_cycle_is_held_and_the_start_that_does_not_is_claimable(
    world: Estate, a2_waits_on_b: None
) -> None:
    specs(world)
    snap = world.snap()
    nodes = snap.graph_data().nodes

    assert selection.blocked_reason(nodes["A1"], snap, Action.IMPLEMENT) == CYCLE
    assert selection.blocked_reason(nodes["A3"], snap, Action.IMPLEMENT) is None


def test_a_wave_holds_a_start_that_closes_a_cycle_with_a_start_another_run_reserved(
    world: Estate, a2_waits_on_b: None
) -> None:
    specs(world, a3_priority=90)
    snap = world.snap()
    found, _ = selection.candidates(snap, None)

    result = selection.select(found, snap, 10, {"strong": 10}, reserved=["A1"], strong=["strong"])

    assert "A3" not in [entry["id"] for entry in result.chosen]
    assert f"A3: {CYCLE}" in result.held


def test_waits_on_lists_the_ready_tasks_the_start_would_make_wait_and_the_graph_does_not(
    world: Estate, a2_waits_on_b: None
) -> None:
    specs(world)
    snap = world.snap()
    node = snap.graph_data().nodes["A1"]

    assert base_waits(snap, node) == ([], [])
    assert waits_on(snap, node) == (["B1"], [])
    assert closes_knot(snap, node) == (["B1"], ["B1", "A", "A2", "B", "B1"])


def test_a_released_hold_is_no_wait_of_the_cycle_a_start_would_close(
    world: Estate, a2_waits_on_b: None
) -> None:
    specs(world)
    snap = world.snap()
    wait_graph(snap)
    snap._released = {"A2": Release("A2", "B", "api:g", ("A2", "B", "A2"))}

    assert closes_knot(snap, snap.graph_data().nodes["A1"]) is None


def test_a_start_is_free_when_the_holder_lands_by_itself(
    world: Estate, a2_waits_on_b: None
) -> None:
    specs(world, a1_merge=Merge.SPEC)
    snap = world.snap()

    assert closes_knot(snap, snap.graph_data().nodes["A1"]) is None


def test_a_start_never_closes_a_cycle_through_a_task_of_its_own_plan(world: Estate) -> None:
    world.add("S", kind=NodeKind.SPEC, status=Status.READY)
    world.add("P", kind=NodeKind.PLAN, parent="S", status=Status.READY)
    world.add("T1", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    world.add("T2", parent="P", merge=Merge.PARENT, frontmatter=files("f"))
    snap = world.snap()

    assert closes_knot(snap, snap.graph_data().nodes["T1"]) is None


def test_a_node_that_already_waits_is_not_checked(world: Estate) -> None:
    specs(world)
    world.add("X", frontmatter=files("x"))
    world.add("A4", parent="A", merge=Merge.PARENT, depends=("X",), frontmatter=files("y"))
    snap = world.snap()
    node = snap.graph_data().nodes["A4"]

    assert base_waits(snap, node)[0] == [Wait("X", "edge")]
    assert closes_knot(snap, node) is None


def test_a_node_sharing_no_file_with_a_ready_task_is_never_searched(
    world: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    searches: list[str] = []
    original = closes_knot.__globals__["_shortest_path"]
    monkeypatch.setattr(
        "taskmanager.engine.snapshot._shortest_path",
        lambda *a: searches.append("search") or original(*a),
    )
    world.add("T1", frontmatter=files("f"))
    world.add("T2", frontmatter=files("g"))
    snap = world.snap()

    for node in snap.graph_data().nodes.values():
        waits_on(snap, node)
    selection.candidates(snap, None)

    assert searches == []


def test_a_knot_of_nodes_that_are_not_ready_has_no_task_to_propose(
    world: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("T1", status=Status.IMPLEMENTED)
    world.add("T2", status=Status.IMPLEMENTED)
    monkeypatch.setattr(
        "taskmanager.engine.discovery.wait_graph", lambda _: {"T1": {"T2"}, "T2": {"T1"}}
    )

    assert _proposed(world.snap(), frozenset({"T1", "T2"})) is None
