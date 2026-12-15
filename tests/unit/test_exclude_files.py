"""An excluded node that a concurrent run of the same tick is about to claim takes its declared
files as a chosen node does; one that cannot run this wave takes none."""

import sys

import pytest
from test_selection import Estate, chosen, wave

from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import LifecycleError
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Merge, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.stepgraph import Snapshot


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    world = Estate(memory_estate)
    world.add("A", frontmatter={"declared_files": ["api/shared.py"]}, priority=90)
    world.add("B", frontmatter={"declared_files": ["api/shared.py"]}, priority=80)
    return world


def test_select_with_the_first_excluded_holds_the_second_for_the_shared_file(
    world: Estate,
) -> None:
    w = wave(world, exclude=("A",))
    assert chosen(w) == []
    assert w.held == ["A: excluded by args", "B: declared_files overlap A"]


def test_select_with_nothing_excluded_chooses_the_first_and_holds_the_second(
    world: Estate,
) -> None:
    w = wave(world)
    assert chosen(w) == [("A", "implement")]
    assert w.held == ["B: declared_files overlap A"]


def test_select_with_the_excluded_node_ordered_last_still_holds_the_other(
    world: Estate,
) -> None:
    w = wave(world, exclude=("B",))
    assert chosen(w) == []
    assert w.held == ["A: declared_files overlap B", "B: excluded by args"]


def test_an_excluded_review_reserves_no_files(memory_estate: DatabaseManager) -> None:
    world = Estate(memory_estate)
    world.add("A", status=Status.IMPLEMENTED, frontmatter={"declared_files": ["api/shared.py"]})
    candidates_module = sys.modules["taskmanager.engine.selection.candidates"]

    assert candidates_module._reserved(["A"], world.snap(), only_claimable=True) == {}


def test_an_excluded_review_does_not_free_a_fix_from_the_file_wait(
    memory_estate: DatabaseManager,
) -> None:
    world = Estate(memory_estate)
    world.add("A", status=Status.IMPLEMENTED, frontmatter={"declared_files": ["api/shared.py"]})
    world.add(
        "B",
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        frontmatter={"declared_files": ["api/shared.py"]},
    )
    w = wave(world, exclude=("A",))
    assert chosen(w) == []
    assert w.held == ["B: declared files wait on A to land", "A: excluded by args"]


def test_select_scoped_to_one_spec_holds_a_node_sharing_a_file_with_an_excluded_node_of_another(
    memory_estate: DatabaseManager,
) -> None:
    world = Estate(memory_estate)
    world.add("S1", kind=NodeKind.SPEC)
    world.add("S2", kind=NodeKind.SPEC)
    world.add("A", parent="S1", frontmatter={"declared_files": ["api/shared.py"]})
    world.add("B", parent="S2", frontmatter={"declared_files": ["api/shared.py"]})
    w = wave(world, specs=["S2"], exclude=("A",))
    assert chosen(w) == []
    assert w.held == ["B: declared_files overlap A"]


def test_select_with_an_excluded_id_the_estate_lacks_reserves_nothing(
    memory_estate: DatabaseManager,
) -> None:
    world = Estate(memory_estate)
    world.add("B", frontmatter={"declared_files": ["api/shared.py"]})
    w = wave(world, exclude=("GONE",))
    assert chosen(w) == [("B", "implement")]
    assert w.held == []


def test_select_with_an_excluded_node_the_lifecycle_cannot_read_reserves_nothing(
    world: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored nodes cannot reach a lifecycle error, so the module's own `next_step` raises it."""
    readable = selection.next_step

    def unreadable(node: Node, snap: Snapshot) -> tuple[Action | None, str | None]:
        if node.id == "A":
            raise LifecycleError("REVIEWED with no outcome")
        return readable(node, snap)

    monkeypatch.setattr(selection, "next_step", unreadable)
    monkeypatch.setattr(
        sys.modules["taskmanager.engine.selection.candidates"], "next_step", unreadable
    )
    w = wave(world, exclude=("A",))
    assert chosen(w) == [("B", "implement")]
    assert w.held == ["A: excluded by args"]


def container_fix_estate(memory_estate: DatabaseManager) -> Estate:
    world = Estate(memory_estate)
    world.add("S", kind=NodeKind.SPEC)
    world.add(
        "P",
        kind=NodeKind.PLAN,
        parent="S",
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review=True,
        fix=True,
    )
    world.add(
        "DONE",
        parent="P",
        status=Status.COMPLETED,
        frontmatter={"declared_files": ["api/shared.py"]},
    )
    world.add("OTHER", parent="S", frontmatter={"declared_files": ["api/shared.py"]}, priority=1)
    return world


def test_select_leaves_a_node_landing_elsewhere_free_of_a_container_fix_chosen_this_wave(
    memory_estate: DatabaseManager,
) -> None:
    w = wave(container_fix_estate(memory_estate))

    assert chosen(w) == [("P", "fix"), ("OTHER", "implement")]
    assert w.held == []


def test_select_leaves_a_node_landing_elsewhere_free_of_an_excluded_container_fix(
    memory_estate: DatabaseManager,
) -> None:
    w = wave(container_fix_estate(memory_estate), exclude=("P",))

    assert chosen(w) == [("OTHER", "implement")]
    assert w.held == ["P: excluded by args"]


def test_select_holds_a_node_of_the_container_sharing_a_file_with_its_fix_chosen_this_wave(
    memory_estate: DatabaseManager,
) -> None:
    world = container_fix_estate(memory_estate)
    world.add(
        "INSIDE",
        parent="P",
        merge=Merge.PARENT,
        frontmatter={"declared_files": ["api/shared.py"]},
        priority=1,
    )

    w = wave(world)

    assert ("P", "fix") in chosen(w)
    assert "INSIDE: declared_files overlap P" in w.held


def waiting_estate(memory_estate: DatabaseManager) -> Estate:
    world = Estate(memory_estate)
    world.add("DEP", frontmatter={"declared_files": ["api/dep.py"]}, priority=1)
    world.add(
        "WAITER",
        depends=("DEP",),
        frontmatter={"declared_files": ["api/shared.py"]},
        priority=90,
    )
    world.add("B", frontmatter={"declared_files": ["api/shared.py"]}, priority=80)
    return world


def test_select_with_an_excluded_node_waiting_on_a_dependency_chooses_the_sharing_node(
    memory_estate: DatabaseManager,
) -> None:
    w = wave(waiting_estate(memory_estate), exclude=("WAITER",))

    assert chosen(w) == [("B", "implement"), ("DEP", "implement")]
    assert w.held == ["WAITER: waits on DEP"]


def test_select_with_an_excluded_node_that_could_run_holds_the_sharing_node(
    memory_estate: DatabaseManager,
) -> None:
    world = waiting_estate(memory_estate)
    w = wave(world, exclude=("B",))

    assert ("WAITER", "implement") not in chosen(w)
    assert chosen(w) == [("DEP", "implement")]


def test_select_with_a_reserved_node_that_waits_still_holds_the_sharing_node(
    memory_estate: DatabaseManager,
) -> None:
    snap = waiting_estate(memory_estate).snap()
    found, _ = selection.candidates(snap, None)
    result = selection.select(
        found, snap, 10, {"strong": 10}, reserved=("WAITER",), strong=["strong"]
    )

    assert [entry["id"] for entry in result.chosen] == ["DEP"]
    assert result.held == ["B: declared_files overlap WAITER"]


def test_select_names_every_node_whose_files_a_held_node_overlaps(
    memory_estate: DatabaseManager,
) -> None:
    world = Estate(memory_estate)
    world.add("A", frontmatter={"declared_files": ["api/a.py"]}, priority=90)
    world.add("B", frontmatter={"declared_files": ["api/b.py"]}, priority=80)
    world.add("C", frontmatter={"declared_files": ["api/a.py", "api/b.py"]}, priority=70)

    w = wave(world)

    assert w.held == ["C: declared_files overlap A, B"]
