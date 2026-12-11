import pytest
from test_selection import MIGRATION, Estate, wave

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.snapshot import base_waits, closes_knot, wait_graph, wait_knots, waits_on

CYCLE = "starting it closes a wait cycle: A2 <- B <- B1 <- A <- A2"


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def specs(
    world: Estate,
    a1_status: Status = Status.IMPLEMENTING,
    low: int | None = None,
    a1_merge: Merge = Merge.PARENT,
) -> None:
    """Two specs on one target: A1 and B1 share f, A2 and B2 share g, and only A1 may have started."""
    for spec in ("A", "B"):
        world.add(spec, kind=NodeKind.SPEC, status=Status.READY)
    claimed = Status.READY if a1_status == Status.IMPLEMENTING else None
    world.add(
        "A1",
        parent="A",
        status=a1_status,
        claimed_from=claimed,
        merge=a1_merge,
        frontmatter=files("f"),
    )
    rest = {} if low is None else {"priority": low}
    world.add("A2", parent="A", merge=Merge.PARENT, frontmatter=files("g"), **rest)
    world.add("B1", parent="B", merge=Merge.PARENT, frontmatter=files("f"), **rest)
    world.add("B2", parent="B", merge=Merge.PARENT, frontmatter=files("g"))


def test_a_start_that_would_close_a_cycle_is_held_and_the_start_that_does_not_is_claimable(
    world: Estate,
) -> None:
    specs(world)
    snap = world.snap()
    nodes = snap.graph_data().nodes

    assert selection.blocked_reason(nodes["B2"], snap, Action.IMPLEMENT) == CYCLE
    assert selection.blocked_reason(nodes["A2"], snap, Action.IMPLEMENT) is None


def test_waits_on_lists_the_ready_tasks_the_start_would_make_wait_and_the_graph_does_not(
    world: Estate,
) -> None:
    specs(world)
    snap = world.snap()
    node = snap.graph_data().nodes["B2"]

    assert base_waits(snap, node) == ([], [])
    assert waits_on(snap, node) == (["A2"], [])
    assert closes_knot(snap, node) == (["A2"], ["A2", "B", "B1", "A", "A2"])
    assert wait_graph(snap)["A2"] == set()
    assert wait_knots(snap) == []


def test_a_start_is_free_when_the_holder_lands_by_itself(world: Estate) -> None:
    specs(world, a1_merge=Merge.SPEC)
    snap = world.snap()

    assert closes_knot(snap, snap.graph_data().nodes["B2"]) is None


def test_two_starts_that_close_a_cycle_only_together_are_one_chosen_and_one_held(
    world: Estate,
) -> None:
    specs(world, a1_status=Status.READY, low=1)

    w = wave(world, size=2)

    ids = [entry["id"] for entry in w.chosen]
    assert "A1" in ids
    assert "B2" not in ids
    assert f"B2: {CYCLE}" in w.held


def test_a_node_another_run_is_about_to_start_counts_as_started(world: Estate) -> None:
    specs(world, a1_status=Status.READY, low=1)

    w = wave(world, exclude=("A1",))

    assert f"B2: {CYCLE}" in w.held


def test_a_migration_writers_start_is_checked_against_the_chain_it_would_hold(
    world: Estate,
) -> None:
    for spec in ("A", "B"):
        world.add(spec, kind=NodeKind.SPEC, status=Status.READY)
    world.add("A1", parent="A", merge=Merge.PARENT, frontmatter=files(*MIGRATION))
    world.add("A2", parent="A", merge=Merge.PARENT, frontmatter=files("g"))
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
    snap = world.snap()

    assert closes_knot(snap, snap.graph_data().nodes["A1"]) == (
        ["B1"],
        ["B1", "A", "A2", "B", "B1"],
    )


def test_a_node_that_already_waits_is_not_checked(world: Estate) -> None:
    specs(world)
    world.add("X", frontmatter=files("x"))
    world.add("B3", parent="B", merge=Merge.PARENT, depends=("X",), frontmatter=files("g"))
    snap = world.snap()
    node = snap.graph_data().nodes["B3"]

    assert base_waits(snap, node)[0] == ["X"]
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
