"""A lock holds a node only on a conflicting key on the branch its edits land on: one case per row
of the lock domain table, read from one estate built for the module."""

import shutil
from collections.abc import Generator
from pathlib import Path

import pytest
from test_selection import Estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.lockscope import LockKey, LockType, parse_key
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Merge, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.heuristics import RecommendationEngine
from taskmanager.engine.monitor import _watched
from taskmanager.engine.selection import select
from taskmanager.engine.selection.candidates import Candidate
from taskmanager.engine.snapshot import SnapshotBuilder, file_holders, lock_peers
from taskmanager.engine.stepgraph import Snapshot


def files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def started(world: Estate, node_id: str, parent: str, path: str, merge: Merge) -> None:
    world.add(
        node_id,
        parent=parent,
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        merge=merge,
        frontmatter=files(path),
    )


def ready(world: Estate, node_id: str, parent: str, path: str, merge: Merge) -> None:
    world.add(node_id, parent=parent, merge=merge, frontmatter=files(path))


def spec(world: Estate, spec_id: str, merge_on: str | None = None) -> None:
    extra = {} if merge_on is None else {"merge_on": merge_on}
    world.add(spec_id, kind=NodeKind.SPEC, status=Status.READY, frontmatter=extra)


def plan(world: Estate, plan_id: str, parent: str) -> None:
    world.add(plan_id, kind=NodeKind.PLAN, parent=parent, status=Status.READY, merge=Merge.PARENT)


@pytest.fixture(scope="module")
def world(
    estate_template: Path, tmp_path_factory: pytest.TempPathFactory
) -> Generator[tuple[Estate, Snapshot]]:
    root = tmp_path_factory.mktemp("lock-domain") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    with DatabaseManager(root / ".taskmanager") as db:
        w = Estate(db)
        parent = Merge.PARENT
        spec(w, "S1")
        plan(w, "P1", "S1")
        plan(w, "P2", "S1")
        started(w, "same1", "P1", "same.py", parent)
        ready(w, "same2", "P1", "same.py", parent)
        ready(w, "same3", "P1", "same.py", parent)
        ready(w, "plans2", "P2", "same.py", parent)
        spec(w, "S2")
        plan(w, "P3", "S2")
        ready(w, "specs2", "P3", "same.py", parent)
        spec(w, "L1", "release/x")
        spec(w, "L2", "release/x")
        plan(w, "PL1", "L1")
        plan(w, "PL2", "L2")
        started(w, "land1", "PL1", "land.py", parent)
        ready(w, "land2", "PL2", "land.py", parent)
        spec(w, "T3", "release/0.3.30")
        spec(w, "T4", "release/0.4")
        plan(w, "PT3", "T3")
        plan(w, "PT4", "T4")
        started(w, "new1", "PT4", "targets.py", parent)
        ready(w, "old1", "PT3", "targets.py", parent)
        plan(w, "PQ", "S1")
        ready(w, "pair1", "PQ", "pair.py", parent)
        ready(w, "pair2", "PQ", "pair.py", parent)
        ready(w, "apart", "P2", "pair.py", parent)
        spec(w, "D1")
        spec(w, "D2")
        started(w, "top1", "D1", "top.py", Merge.SPEC)
        ready(w, "top2", "D2", "top.py", Merge.SPEC)
        plan(w, "PF", "S1")
        w.add("fixed", parent="PF", status=Status.DONE, merge=parent, frontmatter=files("fix.py"))
        ready(w, "after", "PF", "fix.py", parent)
        w.add(
            "FP",
            kind=NodeKind.PLAN,
            parent="S2",
            status=Status.REVIEWED,
            outcome=Outcome.REJECT,
            review=True,
            fix=True,
            merge=parent,
        )
        started(w, "child", "FP", "child.py", parent)
        w.lease("child", ("api:child.py",))
        yield w, w.snap()


def holders(world: tuple[Estate, Snapshot], node_id: str) -> list[str]:
    _, snap = world
    return file_holders(snap, snap.graph_data().nodes[node_id])


def test_two_tasks_under_one_plan_hold_each_other(world: tuple[Estate, Snapshot]) -> None:
    assert holders(world, "same2") == ["same1"]
    assert holders(world, "same3") == ["same1"]


def test_a_containers_fix_holds_the_keys_its_children_hold_on_its_branch_and_no_other(
    world: tuple[Estate, Snapshot],
) -> None:
    _, snap = world
    wanted = [LockKey(parse_key("api:child.py"), LockType.EXCLUSIVE)]

    found = SnapshotBuilder.conflicts(wanted, "FP", snap)

    assert {path: holder.task_id for path, holder in found.items()} == {"api:child.py": "child"}
    assert SnapshotBuilder.conflicts(wanted, "TOP:main", snap) == {}


def test_tasks_in_two_plans_of_one_spec_hold_nothing(world: tuple[Estate, Snapshot]) -> None:
    assert holders(world, "plans2") == []


def test_tasks_in_two_specs_on_one_land_on_hold_nothing(world: tuple[Estate, Snapshot]) -> None:
    assert holders(world, "land2") == []


def test_tasks_in_two_specs_on_different_targets_hold_nothing(
    world: tuple[Estate, Snapshot],
) -> None:
    assert holders(world, "specs2") == []


def test_a_node_landing_on_release_0_4_holds_no_node_landing_on_a_release_0_3_branch(
    world: tuple[Estate, Snapshot],
) -> None:
    assert holders(world, "old1") == []
    _, snap = world
    nodes = snap.graph_data().nodes
    assert lock_peers(snap, nodes["new1"]) == []


def test_two_tasks_landing_straight_on_one_target_hold_each_other(
    world: tuple[Estate, Snapshot],
) -> None:
    assert holders(world, "top2") == ["top1"]


def test_a_hold_ends_when_the_holder_lands_on_the_domains_branch(
    world: tuple[Estate, Snapshot],
) -> None:
    assert holders(world, "after") == []


def test_a_live_row_of_another_domain_is_no_conflict_for_the_claims_check(
    world: tuple[Estate, Snapshot],
) -> None:
    _, snap = world
    wanted = [LockKey(parse_key("api:child.py"), LockType.EXCLUSIVE)]

    assert SnapshotBuilder.conflicts(wanted, "P1", snap) == {}


def test_a_wave_reserves_a_key_only_against_a_node_of_its_own_domain(
    world: tuple[Estate, Snapshot],
) -> None:
    _, snap = world
    nodes = snap.graph_data().nodes
    free = {"standard": 5, "strong": 5}

    other = select(
        [_candidate(nodes["plans2"])], snap, 5, free, reserved=["same2"], strong=["strong"]
    )
    same = select(
        [_candidate(nodes["same3"])], snap, 5, free, reserved=["same2"], strong=["strong"]
    )

    assert [c["id"] for c in other.chosen] == ["plans2"]
    assert same.chosen == []
    assert same.held == ["same3: declared_files overlap same2"]


def test_a_batch_keeps_conflicting_keys_apart_only_inside_one_domain(
    world: tuple[Estate, Snapshot],
) -> None:
    w, _ = world
    engine = RecommendationEngine(w.nodes, w.runtime, w.builder)

    ids = [task.task_id for task in engine.get_next_tasks(limit=50)]

    assert {"plans2", "land2", "specs2", "old1"} <= set(ids)
    assert len({"pair1", "pair2"} & set(ids)) == 1
    assert "apart" in ids


def test_the_monitor_watches_only_a_node_with_a_key_in_its_domain(
    world: tuple[Estate, Snapshot],
) -> None:
    _, snap = world

    assert "top1" in _watched(snap, ["D2"])
    assert not {"same1", "plans2", "land1"} & _watched(snap, ["S2"])


def _candidate(node: Node) -> Candidate:
    return Candidate(node=node, action=Action.IMPLEMENT, model="standard", job=None, repos=["api"])
