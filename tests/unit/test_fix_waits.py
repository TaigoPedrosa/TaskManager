import pytest
from test_selection import APP, Estate, wave

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine import selection
from taskmanager.engine.snapshot import waits_on


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def rejected(
    world: Estate, node_id: str, parent: str | None = None, kind: NodeKind = NodeKind.TASK
) -> Node:
    return world.add(
        node_id,
        kind=kind,
        parent=parent,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review=True,
        fix=True,
        frontmatter=APP,
    )


def test_a_rejected_tasks_fix_waits_on_a_started_task_declaring_its_file(world: Estate) -> None:
    node = rejected(world, "T")
    world.add("U", status=Status.IMPLEMENTING, claimed_from=Status.READY, frontmatter=APP)
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.FIX) == "declared files wait on U to land"
    assert waits_on(snap, node) == (["U"], [])


def test_a_rejected_tasks_fix_is_claimable_once_the_holder_has_landed(world: Estate) -> None:
    node = rejected(world, "T")
    world.add("U", status=Status.COMPLETED, frontmatter=APP)
    assert selection.blocked_reason(node, world.snap(), Action.FIX) is None


def test_a_landed_containers_fix_waits_on_a_holder_of_a_descendants_file(world: Estate) -> None:
    node = world.add(
        "P",
        kind=NodeKind.PLAN,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review=True,
        fix=True,
    )
    world.add("C", parent="P", status=Status.LANDED, frontmatter=APP)
    world.add("U", status=Status.IMPLEMENTED, frontmatter=APP)
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.FIX) == "declared files wait on U to land"
    assert waits_on(snap, node) == (["U"], [])


def test_a_wave_holds_a_fix_behind_the_file_holder(world: Estate) -> None:
    rejected(world, "T")
    world.add("U", status=Status.IMPLEMENTED, frontmatter=APP)
    assert "T: declared files wait on U to land" in wave(world).held


def test_a_ready_task_waits_on_a_rejected_task_before_its_fix_is_claimed(world: Estate) -> None:
    rejected(world, "T")
    ready = world.add("R", frontmatter=APP)
    assert waits_on(world.snap(), ready) == (["T"], [])


def test_a_ready_task_still_waits_on_a_task_while_its_fix_runs(world: Estate) -> None:
    world.add("T", status=Status.FIXING, claimed_from=Status.REVIEWED, frontmatter=APP)
    ready = world.add("R", frontmatter=APP)
    assert waits_on(world.snap(), ready) == (["T"], [])
