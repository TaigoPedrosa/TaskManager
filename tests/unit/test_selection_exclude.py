"""An excluded node is the one a concurrent run of the same tick is about to claim, so its declared
files are as taken as a chosen node's."""

import pytest
from test_selection import Estate, chosen, wave

from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import LifecycleError
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.stepgraph import Snapshot

OVERLAP = "declared_files overlap a node chosen this wave"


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
    assert w.held == ["A: excluded by args", f"B: {OVERLAP}"]


def test_select_with_nothing_excluded_chooses_the_first_and_holds_the_second(
    world: Estate,
) -> None:
    w = wave(world)
    assert chosen(w) == [("A", "implement")]
    assert w.held == [f"B: {OVERLAP}"]


def test_select_with_the_excluded_node_ordered_last_still_holds_the_other(
    world: Estate,
) -> None:
    w = wave(world, exclude=("B",))
    assert chosen(w) == []
    assert w.held == [f"A: {OVERLAP}", "B: excluded by args"]


def test_select_with_an_excluded_review_reserves_no_files(memory_estate: DatabaseManager) -> None:
    world = Estate(memory_estate)
    world.add("A", status=Status.IMPLEMENTED, frontmatter={"declared_files": ["api/shared.py"]})
    world.add(
        "B",
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        frontmatter={"declared_files": ["api/shared.py"]},
    )
    w = wave(world, exclude=("A",))
    assert chosen(w) == [("B", "fix")]
    assert w.held == ["A: excluded by args"]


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
    assert w.held == [f"B: {OVERLAP}"]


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


def test_select_holds_a_node_sharing_a_file_with_a_container_fix_chosen_this_wave(
    memory_estate: DatabaseManager,
) -> None:
    w = wave(container_fix_estate(memory_estate))

    assert chosen(w) == [("P", "fix")]
    assert w.held == [f"OTHER: {OVERLAP}"]


def test_select_holds_a_node_sharing_a_file_with_an_excluded_container_fix(
    memory_estate: DatabaseManager,
) -> None:
    w = wave(container_fix_estate(memory_estate), exclude=("P",))

    assert chosen(w) == []
    assert w.held == ["P: excluded by args", f"OTHER: {OVERLAP}"]
