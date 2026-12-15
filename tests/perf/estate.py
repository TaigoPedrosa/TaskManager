"""An estate of any size, seeded straight through `NodeRepository`: no import, no validation, so
a 1,000-node estate seeds in a second. Every test that needs scale builds one here.
"""

import random
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from support.closing import closed_with_test

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Node, NodeRelation, NodeSection
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository

# One spec + `plans` plans + `plans * tasks_per_plan` tasks.
SMALL = {"plans": 1, "tasks_per_plan": 3}  # 5 nodes
LARGE = {"plans": 5, "tasks_per_plan": 8}  # 46 nodes
SCALE = {"plans": 111, "tasks_per_plan": 8}  # 1,000 nodes
_SECTION_KEYS = ("objective", "acceptance", "body", "context")


def seed(
    root: Path,
    plans: int,
    tasks_per_plan: int = 8,
    edges_per_task: int = 2,
    section_bytes: int = 2400,
    seed: int = 1,
) -> NodeRepository:
    """One spec, `plans` plans of `tasks_per_plan` tasks each, every task with dependency edges
    to earlier tasks and four sections, all written in one transaction."""
    rng = random.Random(seed)
    db = closed_with_test(DatabaseManager(root / ".taskmanager"))
    db.init_all()
    node_repo = NodeRepository(db)

    with node_repo.transaction():
        spec_id = "SPEC"
        node_repo.save_node(Node(id=spec_id, kind=NodeKind.SPEC, title="Perf spec"))

        body = "x" * section_bytes
        earlier: list[str] = []
        for p in range(plans):
            plan_id = f"P{p}"
            node_repo.save_node(Node(id=plan_id, kind=NodeKind.PLAN, title=f"Plan {p}"))
            node_repo.add_relation(
                NodeRelation(
                    source_id=spec_id, target_id=plan_id, relation_type=RelationType.CONTAINS
                )
            )
            for t in range(tasks_per_plan):
                task_id = f"{plan_id}-T{t}"
                node_repo.save_node(
                    Node(
                        id=task_id,
                        kind=NodeKind.TASK,
                        title=task_id,
                        target_repo=".",
                        frontmatter={"declared_files": [f"src/{task_id}.py"]},
                    )
                )
                node_repo.add_relation(
                    NodeRelation(
                        source_id=plan_id, target_id=task_id, relation_type=RelationType.CONTAINS
                    )
                )
                for i, key in enumerate(_SECTION_KEYS):
                    node_repo.save_section(
                        NodeSection(
                            node_id=task_id,
                            section_key=key,
                            ordinal=i,
                            header=f"## {key.title()}",
                            content=body,
                        )
                    )
                for dep in rng.sample(earlier, k=min(edges_per_task, len(earlier))):
                    node_repo.add_relation(
                        NodeRelation(
                            source_id=task_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                        )
                    )
                earlier.append(task_id)
    return node_repo


def open_repo(root: Path) -> NodeRepository:
    db = closed_with_test(DatabaseManager(root / ".taskmanager"))
    db.init_all()
    return NodeRepository(db)


@contextmanager
def count_statements(db: DatabaseManager) -> Iterator[list[int]]:
    """Every statement run on `db`'s state and cache connections from here until the block
    exits, as a one-item list so the caller can read it after the `with` closes."""
    count = [0]

    def trace(_: str) -> None:
        count[0] += 1

    with db.get_state_connection() as state, db.get_cache_connection() as cache:
        pass
    state.set_trace_callback(trace)
    cache.set_trace_callback(trace)
    try:
        yield count
    finally:
        # Not through get_state_connection(): its schema check is a statement of its own.
        state.set_trace_callback(None)
        cache.set_trace_callback(None)
