import pytest
from test_snapshot import Estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.lockscope import conflicts
from taskmanager.core.status import Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.snapshot import SnapshotBuilder, file_holders


@pytest.fixture
def estate(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def started(estate: Estate, node_id: str, files: list[str], parent: str | None = None) -> None:
    estate.add(
        node_id,
        parent=parent,
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        target_repo="api",
        frontmatter={"declared_files": files},
    )


def test_file_holders_computes_each_nodes_lock_set_once_per_snapshot(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("P", NodeKind.PLAN, status=Status.READY)
    for n in range(60):
        estate.add(
            f"T{n:02}",
            parent="P",
            status=Status.READY,
            target_repo="api",
            frontmatter={"declared_files": [f"f{n % 5}.py"]},
        )
    started(estate, "H", ["f0.py"], parent="P")
    snap = estate.builder.build()
    calls: list[str] = []
    real = SnapshotBuilder.lock_set

    def counting(node_id: str, snapshot: object) -> list[str]:
        calls.append(node_id)
        return real(node_id, snapshot)  # type: ignore[arg-type]

    monkeypatch.setattr(SnapshotBuilder, "lock_set", staticmethod(counting))
    for node_id in snap.nodes:
        file_holders(snap, estate.nodes.get_node(node_id))  # type: ignore[arg-type]
    assert sorted(calls) == sorted(snap.nodes)


def test_a_snapshot_built_after_a_declared_files_write_answers_with_the_new_files(
    estate: Estate,
) -> None:
    estate.add(
        "W", status=Status.READY, target_repo="api", frontmatter={"declared_files": ["a.py"]}
    )
    started(estate, "H", ["b.py"])
    waiter = estate.nodes.get_node("W")
    assert waiter is not None
    assert file_holders(estate.builder.build(), waiter) == []
    started(estate, "H", ["a.py"])
    assert file_holders(estate.builder.build(), waiter) == ["H"]


def test_the_index_answers_what_a_scan_of_every_node_answers(estate: Estate) -> None:
    estate.add("P", NodeKind.PLAN, status=Status.READY)
    estate.add(
        "W",
        parent="P",
        status=Status.READY,
        target_repo="api",
        frontmatter={"declared_files": ["a.py", "b.py"]},
    )
    started(estate, "H1", ["a.py"])
    started(estate, "H2", ["b.py", "c.py"])
    started(estate, "H3", ["c.py"])
    snap = estate.builder.build()
    waiter = estate.nodes.get_node("W")
    assert waiter is not None
    mine = SnapshotBuilder.lock_set("W", snap)
    scanned = [
        other
        for other in ("H1", "H2", "H3")
        if any(conflicts(a, b) for a in mine for b in SnapshotBuilder.lock_set(other, snap))
    ]
    assert file_holders(snap, waiter) == scanned == ["H1", "H2"]
