"""How a node's lock keys hold others, all read from one estate: two shared keys on one scope run
side by side, a key under an exclusive one waits, and a disjoint key in the same file never does."""

import json
from collections.abc import Generator
from dataclasses import dataclass

import pytest
from lifecycle_estate import add, gated, push_main, stored
from support.proofs import prove
from test_estate import fast_templates, make_estate  # noqa: F401

from taskmanager.core.enums import LockType, NodeKind, RelationType, VerificationType
from taskmanager.core.models import NodeRelation, NodeVerification
from taskmanager.core.status import Action
from taskmanager.engine import selection
from taskmanager.engine.claims import Claims
from taskmanager.engine.discovery import discover
from taskmanager.engine.heuristics import RecommendationEngine
from taskmanager.engine.snapshot import SnapshotBuilder, file_holders


@dataclass(frozen=True)
class Seen:
    chosen: set[str]
    held: list[str]
    recommended: set[str]
    rows: set[tuple[str, str, str]]
    more_rows: set[tuple[str, str, str]]
    holders: dict[str, list[str]]
    locked: str | None
    free: str | None
    union: list[tuple[str, LockType]]


def task(
    claims: Claims, node_id: str, declared: list[str], shared: list[str], priority: int = 50
) -> None:
    add(claims, node_id, repo="w", files=declared, priority=priority)
    node = stored(claims, node_id)
    if shared:
        claims.nodes.save_node(
            node.model_copy(update={"frontmatter": {**node.frontmatter, "shared_files": shared}})
        )


def row_checked(claims: Claims, node_id: str, shared: list[str]) -> None:
    """A task whose one check names no file, so only its lists give it keys."""
    add(claims, node_id, repo="w", checks=False)
    if shared:
        node = stored(claims, node_id)
        claims.nodes.save_node(node.model_copy(update={"frontmatter": {"shared_files": shared}}))
    claims.nodes.add_verification(
        NodeVerification(
            node_id=node_id,
            verification_type=VerificationType.TEST_COMMAND,
            target_path="row",
            expected_pattern="true",
        )
    )
    prove(claims.nodes, node_id)


def rows_of(claims: Claims, node_id: str) -> set[tuple[str, str, str]]:
    return {
        (lock.file_path, lock.scope, lock.lock_type.value)
        for lock in claims.runtime.list_locks()
        if lock.task_id == node_id
    }


@pytest.fixture(scope="module")
def seen(tmp_path_factory: pytest.TempPathFactory) -> Generator[Seen]:
    claims = make_estate(tmp_path_factory.mktemp("holds"), repos=("w",), config=gated("w"))
    push_main(
        claims.root / "w",
        "c.py",
        "class Alpha:\n    def run(self) -> None:\n        return None\n\n\nclass Beta:\n    pass\n",
    )
    push_main(claims.root / "w", "a.py", "class Config:\n    slots = 1\n")
    push_main(
        claims.root / "w", "b.py", "class Store:\n    def load(self) -> None:\n        pass\n"
    )
    push_main(claims.root / "w", "d.py", "class Registry:\n    pass\n")
    try:
        task(claims, "A1", ["a.py::Config.retries"], ["a.py::Config"])
        task(claims, "A2", ["a.py::Config.timeout"], ["a.py::Config"])
        task(claims, "B1", ["b.py::Store"], [], priority=90)
        task(claims, "B2", ["b.py::Store.load"], [], priority=80)
        task(claims, "C1", ["c.py::Alpha"], ["c.py"], priority=95)
        task(claims, "C2", ["c.py::Alpha.run"], [], priority=10)
        task(claims, "C3", ["c.py::Beta"], [], priority=10)
        row_checked(claims, "D", ["d.py::Registry"])
        row_checked(claims, "E", [])
        add(claims, "PLAN", NodeKind.PLAN)
        task(claims, "U1", ["u.py"], ["v.py"])
        task(claims, "U2", ["v.py"], ["u.py"])
        for child in ("U1", "U2"):
            claims.nodes.add_relation(
                NodeRelation(source_id="PLAN", target_id=child, relation_type=RelationType.CONTAINS)
            )
        payload, _ = discover(claims, specs=None, session="s1", slots=20, max_strong=20)
        wave = json.loads(payload)
        engine = RecommendationEngine(claims.nodes, claims.runtime, claims.snapshots)
        recommended = {t.task_id for t in engine.get_next_tasks(limit=20)}
        assert claims.start("C1", "agent-1", "s1").action == Action.IMPLEMENT
        rows = rows_of(claims, "C1")
        claims.ops.update_node("C1", frontmatter_set={"shared_files": ["c.py", "c2.py"]})
        snap = claims.snapshots.build()
        nodes = snap.graph_data().nodes
        c2 = nodes["C2"]
        yield Seen(
            chosen={entry["id"] for entry in wave["chosen"]},
            held=wave["held"],
            recommended=recommended,
            rows=rows,
            more_rows=rows_of(claims, "C1") - rows,
            holders={n: file_holders(snap, nodes[n]) for n in ("C2", "C3")},
            locked=selection.blocked_reason(c2, snap, Action.IMPLEMENT),
            free=selection.blocked_reason(nodes["C3"], snap, Action.IMPLEMENT),
            union=[(str(k.key), k.mode) for k in SnapshotBuilder.lock_set("PLAN", snap)],
        )
    finally:
        claims.close()


def test_two_nodes_holding_one_key_shared_are_chosen_together(seen: Seen) -> None:
    assert {"A1", "A2"} <= seen.chosen
    assert {"A1", "A2"} <= seen.recommended


def test_a_node_whose_exclusive_key_meets_one_chosen_this_wave_is_held(seen: Seen) -> None:
    assert "B1" in seen.chosen
    assert "B2: declared_files overlap B1" in seen.held
    assert "B2" not in seen.recommended


def test_a_disjoint_key_in_a_file_held_shared_runs_beside_its_holder(seen: Seen) -> None:
    assert {"C1", "C3"} <= seen.chosen
    assert "C2: declared_files overlap C1" in seen.held


def test_a_task_with_only_shared_files_is_not_held_for_declaring_nothing(seen: Seen) -> None:
    assert "D" in seen.chosen
    assert "E: no declared_files" in seen.held


def test_a_claim_writes_one_row_per_key_with_its_scope_and_mode(seen: Seen) -> None:
    assert seen.rows == {
        ("w:c.py", "::Alpha", "exclusive"),
        ("w:c.py", "", "shared"),
        ("w:C1.absent", "", "exclusive"),
    }
    assert seen.more_rows == {("w:c2.py", "", "shared")}


def test_file_holders_hold_behind_a_started_conflicting_key_and_not_a_disjoint_one(
    seen: Seen,
) -> None:
    assert seen.holders == {"C2": ["C1"], "C3": []}
    assert seen.locked == "declared files locked: w:c.py::Alpha.run (exclusive, C1)"
    assert seen.free is None


def test_a_container_holds_a_key_its_children_hold_in_both_modes_exclusive(seen: Seen) -> None:
    assert sorted(seen.union) == [
        ("w:U1.absent", LockType.EXCLUSIVE),
        ("w:U2.absent", LockType.EXCLUSIVE),
        ("w:u.py", LockType.EXCLUSIVE),
        ("w:v.py", LockType.EXCLUSIVE),
    ]
