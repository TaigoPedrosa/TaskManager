import json
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, gated, push_main
from test_estate import fast_templates, make_estate  # noqa: F401

from taskmanager.core.enums import LockType, NodeKind
from taskmanager.core.lockscope import LockKey, lock_domain, parse_key
from taskmanager.core.models import FileLock, Lease, Node
from taskmanager.core.status import Action, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository, keys_overlap
from taskmanager.engine.claims import Claims
from taskmanager.engine.discovery import discover
from taskmanager.engine.heuristics import RecommendationEngine
from taskmanager.engine.snapshot import lock_index


def batch_ids(claims: Claims) -> set[str]:
    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=10)
    data: dict[str, Any] = json.loads(payload)
    return {entry["id"] for entry in data["chosen"]}


def recommended_ids(claims: Claims) -> set[str]:
    engine = RecommendationEngine(claims.nodes, claims.runtime, claims.snapshots)
    return {t.task_id for t in engine.get_next_tasks(limit=10)}


def lock_more(claims: Claims, task: str, key: str) -> dict[str, str]:
    """What `task`'s lease adding `key` mid-step is refused on: each key with its holder's."""
    domain = lock_domain(claims.snapshots.build(), task, Action.IMPLEMENT)
    held = claims.runtime.lock_more(task, [FileLock(domain=domain, file_path=key, task_id=task)])
    return {mine: f"{h.task_id}'s {h.key.key} ({h.mode})" for mine, h in held.items()}


def exclusive(key: str) -> LockKey:
    """`key` as a lock set in the `workers` repository holds it."""
    return LockKey(parse_key(f"workers:{key}"), LockType.EXCLUSIVE)


def estate(tmp_path: Path, held: list[str], wanted: list[str]) -> Claims:
    claims = make_estate(tmp_path, repos=("workers",), config=gated("workers"))
    push_main(claims.root / "workers", "src/a.py", "def f() -> None:\n    return None\n")
    add(claims, "HOLDER", repo="workers", files=held, priority=90)
    add(claims, "WANTER", repo="workers", files=wanted, priority=80)
    return claims


@pytest.mark.parametrize(
    ("held", "wanted"),
    [
        ("tests/unit", "tests/unit/test_x.py"),
        ("tests/unit/test_x.py", "tests/unit"),
        ("src", "src/a.py::f"),
        ("src/a.py::f", "src"),
        ("tests/unit/", "tests/unit/test_x.py"),
        ("tests", "tests/unit/test_x.py"),
    ],
)
def test_a_claim_is_refused_naming_the_holder_when_one_key_holds_the_other(
    tmp_path: Path, held: str, wanted: str
) -> None:
    claims = estate(tmp_path, [held], [wanted])

    assert claims.start("HOLDER", "agent-1", "s1").action == Action.IMPLEMENT
    result = claims.start("WANTER", "agent-2", "s1")

    assert result.action == Action.BLOCKED
    assert (result.reason or "").startswith(
        f"declared files locked: workers:{wanted.removesuffix('/')} (exclusive, HOLDER)"
    )


@pytest.mark.parametrize(
    ("held", "wanted"),
    [
        ("tests/unit", "tests/unit/test_x.py"),
        ("tests/unit/test_x.py", "tests/unit"),
        ("src", "src/a.py::f"),
    ],
)
def test_discovery_and_heuristics_never_offer_both_when_one_key_holds_the_other(
    tmp_path: Path, held: str, wanted: str
) -> None:
    claims = estate(tmp_path, [held], [wanted])

    assert batch_ids(claims) == {"HOLDER"}
    assert recommended_ids(claims) == {"HOLDER"}


def test_a_directory_key_does_not_hold_a_sibling_sharing_its_prefix(tmp_path: Path) -> None:
    claims = estate(tmp_path, ["tests/unit"], ["tests/unit_helpers.py"])

    assert batch_ids(claims) == {"HOLDER", "WANTER"}
    assert recommended_ids(claims) == {"HOLDER", "WANTER"}
    claims.start("HOLDER", "agent-1", "s1")
    assert claims.start("WANTER", "agent-2", "s1").action == Action.IMPLEMENT


def test_declaring_a_path_mid_step_is_refused_naming_a_holder_across_the_directory(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path, ["tests/unit"], ["src/b.py"])
    claims.start("HOLDER", "agent-1", "s1")
    claims.start("WANTER", "agent-2", "s1")

    held = lock_more(claims, "WANTER", "workers:tests/unit/test_x.py")
    assert held == {"workers:tests/unit/test_x.py": "HOLDER's tests/unit (exclusive)"}
    assert lock_more(claims, "WANTER", "workers:tests/other/test_x.py") == {}


def test_declaring_a_directory_mid_step_is_refused_over_a_live_file(tmp_path: Path) -> None:
    claims = estate(tmp_path, ["tests/unit/test_x.py"], ["src/b.py"])
    claims.start("HOLDER", "agent-1", "s1")
    claims.start("WANTER", "agent-2", "s1")

    held = lock_more(claims, "WANTER", "workers:tests/unit")
    assert held == {"workers:tests/unit": "HOLDER's tests/unit/test_x.py (exclusive)"}


def test_a_task_may_declare_a_file_under_a_directory_it_holds_itself(tmp_path: Path) -> None:
    claims = estate(tmp_path, ["tests/unit"], ["src/b.py"])
    claims.start("HOLDER", "agent-1", "s1")

    assert lock_more(claims, "HOLDER", "workers:tests/unit/test_x.py") == {}


def test_a_claim_row_write_is_refused_under_a_directory_another_task_holds(
    memory_estate: DatabaseManager,
) -> None:
    nodes = NodeRepository(memory_estate)
    for node_id in ("T1", "T2"):
        nodes.save_node(Node(id=node_id, kind=NodeKind.TASK, title=node_id, status=Status.READY))
    runtime = RuntimeRepository(memory_estate)

    def claim(node_id: str, path: str) -> bool:
        lease = Lease(
            task_id=node_id,
            agent_id="a",
            session_id="s",
            branch_name=f"tm/{node_id}",
            action=Action.IMPLEMENT,
        )
        claimed = Node(
            id=node_id,
            kind=NodeKind.TASK,
            title=node_id,
            status=Status.IMPLEMENTING,
            claimed_from=Status.READY,
        )
        lock = FileLock(domain="P", file_path=path, task_id=node_id)
        return bool(runtime.claim(lease, [lock], claimed))

    assert claim("T1", "w:tests/unit")
    assert not claim("T2", "w:tests/unit/test_x.py")
    assert runtime.get_lease("T2") is None


@pytest.mark.parametrize(
    ("a", "b", "overlap"),
    [
        ("w:tests/unit", "w:tests/unit", True),
        ("w:tests/unit/", "w:tests/unit", True),
        ("w:tests/unit", "w:tests/unit/test_x.py", True),
        ("w:tests", "w:tests/unit/test_x.py", True),
        ("w:src/a.py", "w:src/a.py::f", True),
        ("w:docs/g.md", "w:docs/g.md#Reasons", True),
        ("w:tests/unit", "w:tests/unit_helpers.py", False),
        ("w:tests/unit", "x:tests/unit/test_x.py", False),
        ("w:src/a.py::f", "w:src/a.py::g", False),
        ("w:src/a.py::Cls", "w:src/a.py::Cls.m", True),
        ("w:src/a.py::Cls.m", "w:src/a.py::Cls.n", False),
        ("w:docs/d.md#A", "w:docs/d.md#A#B", True),
        ("w:docs/d.md#A#B", "w:docs/d.md#A#C", False),
        ("w:docs/d.md#A[1]", "w:docs/d.md#A#B", True),
        ("w:docs/d.md#A[2]", "w:docs/d.md#A#B", False),
        ("w:docs/a\\#b.md", "w:docs/a.md", False),
        ("w:docs/a\\#b.md#H", "w:docs/a\\#b.md", True),
    ],
)
def test_keys_overlap_at_a_path_boundary_within_one_repository(
    a: str, b: str, overlap: bool
) -> None:
    assert keys_overlap(a, b) is overlap
    assert keys_overlap(b, a) is overlap


@pytest.mark.parametrize(
    ("held", "wanted"),
    [
        ("tests/unit", "tests/unit/test_x.py"),
        ("tests/unit/test_x.py", "tests/unit/"),
        ("src", "src/a.py::f"),
        ("src/a.py::f", "src"),
    ],
)
def test_the_lock_index_lists_each_task_under_every_key_it_overlaps(
    tmp_path: Path, held: str, wanted: str
) -> None:
    claims = estate(tmp_path, [held], [wanted])

    _, index = lock_index(claims.snapshots.build())

    assert "HOLDER" in index[exclusive(wanted)]
    assert "WANTER" in index[exclusive(held)]
    assert "WANTER" not in index.get(exclusive("src/b.py"), [])


def test_the_lock_index_keeps_a_sibling_sharing_a_prefix_apart(tmp_path: Path) -> None:
    claims = estate(tmp_path, ["tests/unit"], ["tests/unit_helpers.py"])

    _, index = lock_index(claims.snapshots.build())

    assert "WANTER" not in index[exclusive("tests/unit")]
