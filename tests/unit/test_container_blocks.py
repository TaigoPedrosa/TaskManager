"""A READY container whose unfinished children are all held by work outside it reads
BLOCKED_BY_TASK and names those holders, in every reader."""

import pytest
from lifecycle_estate import unsynced  # noqa: F401
from support.proofs import checked

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Node, NodeRelation
from taskmanager.core.status import DisplayStatus, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import selection
from taskmanager.engine.snapshot import (
    DisplayView,
    SnapshotBuilder,
    children_holders,
    waits_on,
)

pytestmark = pytest.mark.usefixtures("unsynced")


class Plans:
    """Two plans under one spec, their tasks saved straight through the repository."""

    def __init__(self, db: DatabaseManager) -> None:
        self.nodes = NodeRepository(db)
        self.builder = SnapshotBuilder(self.nodes, RuntimeRepository(db), JobRepository(db))
        self.save("S1", NodeKind.SPEC)
        self.save("P1", NodeKind.PLAN, parent="S1")

    def save(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        *,
        parent: str | None = None,
        files: tuple[str, ...] = (),
        status: Status = Status.READY,
        depends: tuple[str, ...] = (),
    ) -> str:
        task = kind == NodeKind.TASK
        self.nodes.save_node(
            Node(
                id=node_id,
                kind=kind,
                title=node_id,
                status=status,
                target_repo="api" if task else None,
                frontmatter={"declared_files": list(files)} if files else {},
            )
        )
        if parent is not None:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )
        for dep in depends:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=node_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                )
            )
        if task:
            checked(self.nodes, node_id)
        return node_id

    def outside(self, slug: str, path: str) -> str:
        """A task in another plan that declares `path` and is implemented but not landed."""
        self.save(f"O-{slug}", NodeKind.PLAN, parent="S1")
        return self.save(
            f"O-{slug}-t", parent=f"O-{slug}", files=(path,), status=Status.IMPLEMENTED
        )

    def inside(self, slug: str, path: str, **kwargs: object) -> str:
        return self.save(f"P1-{slug}", parent="P1", files=(path,), **kwargs)  # type: ignore[arg-type]

    def plan(self) -> Node:
        found = self.nodes.get_node("P1")
        assert found is not None
        return found

    def holders(self) -> list[str]:
        return waits_on(self.builder.build(), self.plan())[0]

    def state(self) -> str:
        return DisplayView(self.builder).display(self.plan())


@pytest.fixture
def plans(memory_estate: DatabaseManager) -> Plans:
    return Plans(memory_estate)


def test_a_plan_whose_tasks_are_each_held_by_outside_work_names_those_holders_and_blocks(
    plans: Plans,
) -> None:
    first = plans.outside("1", "a.py")
    second = plans.outside("2", "b.py")
    plans.inside("one", "a.py")
    plans.inside("two", "b.py")
    snap = plans.builder.build()

    assert sorted(plans.holders()) == sorted([first, second])
    assert sorted(children_holders(snap, plans.plan())) == sorted([first, second])
    assert plans.state() == DisplayStatus.BLOCKED_BY_TASK
    _, held = selection.candidates(snap, ["S1"])
    assert any(line.startswith("P1") and first in line for line in held)


def test_a_plan_with_one_claimable_task_stays_ready(plans: Plans) -> None:
    plans.outside("1", "a.py")
    plans.inside("held", "a.py")
    plans.inside("free", "free.py")

    assert plans.holders() == []
    assert plans.state() == DisplayStatus.READY


def test_a_plan_whose_tasks_wait_only_on_siblings_stays_ready_and_names_no_one(
    plans: Plans,
) -> None:
    first = plans.inside("one", "a.py", status=Status.IMPLEMENTED)
    plans.inside("two", "a.py")

    assert first not in plans.holders()
    assert plans.state() != DisplayStatus.BLOCKED_BY_TASK


def test_a_landed_task_does_not_lift_the_hold_on_the_plan_and_a_sibling_wait_names_only_the_outside(
    plans: Plans,
) -> None:
    first = plans.outside("1", "a.py")
    held = plans.inside("held", "a.py")
    plans.inside("done", "done.py", status=Status.LANDED)
    plans.inside("after", "after.py", depends=(held,))

    assert plans.holders() == [first]
    assert plans.state() == DisplayStatus.BLOCKED_BY_TASK
