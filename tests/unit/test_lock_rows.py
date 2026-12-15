"""A lock row holds its domain, scope and mode; a claim, `lock_more` and `acquire_lease` refuse a
row of another task in the same domain that the conflict matrix says holds it, naming its holder;
`tm run list` shows each row."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, gated, push_main
from test_estate import fast_templates, make_estate  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import LockType, NodeKind
from taskmanager.core.lockscope import Holder, KeyKind, LockKey, ScopeKey
from taskmanager.core.models import FileLock, Lease, Node
from taskmanager.core.status import Action, Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.graph_reader import read_graph
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.snapshot import SnapshotBuilder

EXCLUSIVE, SHARED = LockType.EXCLUSIVE, LockType.SHARED


def lock(
    node_id: str, path: str, scope: str = "", mode: LockType = EXCLUSIVE, domain: str = "P"
) -> FileLock:
    return FileLock(domain=domain, file_path=path, scope=scope, task_id=node_id, lock_type=mode)


def lease(node_id: str, **fields: Any) -> Lease:
    return Lease(
        task_id=node_id,
        agent_id=f"agent-{node_id}",
        session_id="s",
        branch_name=f"tm/{node_id}",
        action=Action.IMPLEMENT,
        **fields,
    )


def claimed(node_id: str) -> Node:
    return Node(
        id=node_id,
        kind=NodeKind.TASK,
        title=node_id,
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
    )


@pytest.fixture
def runtime(memory_estate: DatabaseManager) -> RuntimeRepository:
    nodes = NodeRepository(memory_estate)
    for node_id in ("T1", "T2", "T3"):
        nodes.save_node(Node(id=node_id, kind=NodeKind.TASK, title=node_id, status=Status.READY))
    return RuntimeRepository(memory_estate)


def rows(runtime: RuntimeRepository) -> list[tuple[str, str, str, str, str]]:
    return [
        (r.domain, r.file_path, r.scope, r.task_id, r.lock_type.value) for r in runtime.list_locks()
    ]


def dump(db: DatabaseManager) -> list[str]:
    with db.get_state_connection() as conn:
        return list(conn.iterdump())


def held_by(
    node_id: str, path: str, kind: KeyKind, scope: tuple[str, ...], mode: LockType
) -> Holder:
    return Holder(node_id, LockKey(ScopeKey(path, kind, scope), mode), mode)


def test_a_claim_refused_by_a_conflicting_row_of_its_domain_names_the_holder_and_writes_nothing(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:a.py", "::Config")], claimed("T1"))
    before = dump(runtime.db)

    refused = runtime.claim(
        lease("T2"), [lock("T2", "w:b.py"), lock("T2", "w:a.py", "::Config.load")], claimed("T2")
    )

    assert not refused
    assert refused.held == {
        "w:a.py::Config.load": held_by("T1", "a.py", "symbol", ("Config",), EXCLUSIVE)
    }
    assert dump(runtime.db) == before
    assert runtime.get_lease("T2") is None


def test_two_shared_rows_on_one_scope_both_insert(runtime: RuntimeRepository) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:a.py", "::Config", SHARED)], claimed("T1"))
    assert runtime.claim(lease("T2"), [lock("T2", "w:a.py", "::Config", SHARED)], claimed("T2"))

    assert rows(runtime) == [
        ("P", "w:a.py", "::Config", "T1", "shared"),
        ("P", "w:a.py", "::Config", "T2", "shared"),
    ]


def test_an_exclusive_child_under_a_shared_parent_inserts_and_an_exclusive_parent_refuses(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:a.py", "::Config", SHARED)], claimed("T1"))
    assert runtime.claim(lease("T2"), [lock("T2", "w:a.py", "::Config.retries")], claimed("T2"))

    refused = runtime.claim(lease("T3"), [lock("T3", "w:a.py")], claimed("T3"))

    assert not refused
    assert refused.held == {"w:a.py": held_by("T1", "a.py", "symbol", ("Config",), SHARED)}


def test_a_directory_and_a_scope_of_a_file_under_it_hold_each_other(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:src")], claimed("T1"))
    assert runtime.claim(lease("T2"), [lock("T2", "w:lib/a.py", "::f")], claimed("T2"))

    below = runtime.lock_more("T2", [lock("T2", "w:src/a.py", "::f")])
    above = runtime.lock_more("T1", [lock("T1", "w:lib")])

    assert below == {"w:src/a.py::f": held_by("T1", "src", "file", (), EXCLUSIVE)}
    assert above == {"w:lib": held_by("T2", "lib/a.py", "symbol", ("f",), EXCLUSIVE)}


def test_a_conflicting_row_in_another_domain_does_not_refuse(runtime: RuntimeRepository) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:a.py", domain="P1")], claimed("T1"))
    assert runtime.claim(lease("T2"), [lock("T2", "w:a.py", domain="P2")], claimed("T2"))

    assert rows(runtime) == [
        ("P1", "w:a.py", "", "T1", "exclusive"),
        ("P2", "w:a.py", "", "T2", "exclusive"),
    ]


def test_each_key_is_checked_only_against_rows_of_its_own_domain(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:b.py", domain="P1")], claimed("T1"))

    taken = runtime.claim(
        lease("T2"),
        [lock("T2", "w:a.py", domain="P1"), lock("T2", "w:b.py", domain="P2")],
        claimed("T2"),
    )

    assert taken


def test_a_moved_stored_status_still_refuses_and_names_no_holder(
    runtime: RuntimeRepository,
) -> None:
    moved = claimed("T1").model_copy(update={"claimed_from": Status.IMPLEMENTED})

    refused = runtime.claim(lease("T1"), [lock("T1", "w:a.py")], moved)

    assert not refused
    assert refused.held == {}
    assert runtime.list_locks() == []


def test_lock_more_refuses_a_live_same_domain_holder_and_adds_across_domains(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.claim(lease("T1"), [lock("T1", "w:a.py")], claimed("T1"))
    assert runtime.claim(lease("T2"), [lock("T2", "w:b.py")], claimed("T2"))
    before = dump(runtime.db)

    held = runtime.lock_more("T2", [lock("T2", "w:c.py"), lock("T2", "w:a.py", "::f")])

    assert held == {"w:a.py::f": held_by("T1", "a.py", "file", (), EXCLUSIVE)}
    assert dump(runtime.db) == before
    assert runtime.lock_more("T2", [lock("T2", "w:a.py", domain="Q"), lock("T2", "w:b.py")]) == {}
    assert ("Q", "w:a.py", "", "T2", "exclusive") in rows(runtime)


def test_lock_more_passes_over_an_expired_holder(runtime: RuntimeRepository) -> None:
    stale = datetime.now(tz=UTC) - timedelta(hours=2)
    assert runtime.claim(
        lease("T1", ttl_seconds=60, last_heartbeat=stale), [lock("T1", "w:a.py")], claimed("T1")
    )
    assert runtime.claim(lease("T2"), [], claimed("T2"))

    assert runtime.lock_more("T2", [lock("T2", "w:a.py")]) == {}


def test_acquire_lease_refuses_a_held_key_instead_of_taking_it_over(
    runtime: RuntimeRepository,
) -> None:
    assert runtime.acquire_lease(lease("T1"), [lock("T1", "w:g.md")]) == {}

    held = runtime.acquire_lease(lease("T2"), [lock("T2", "w:g.md", "#Reasons", SHARED)])

    assert held == {"w:g.md#Reasons": held_by("T1", "g.md", "file", (), EXCLUSIVE)}
    assert runtime.get_lease("T2") is None
    assert rows(runtime) == [("P", "w:g.md", "", "T1", "exclusive")]


def test_the_graph_read_carries_each_row_s_domain_scope_and_mode(
    runtime: RuntimeRepository,
) -> None:
    held = [lock("T1", "w:g.md", "#Reasons"), lock("T1", "w:a.py", "::Config", SHARED, "P1")]
    assert runtime.claim(lease("T1"), held, claimed("T1"))

    assert read_graph(runtime.db).file_locks == held


def plan_of_two(tmp_path: Path) -> Claims:
    claims = make_estate(tmp_path, repos=("w",), config=gated("w"))
    add(claims, "P", NodeKind.PLAN)
    add(claims, "RIVAL", parent="P", merge=Merge.PARENT, repo="w", files=["src"])
    add(claims, "WANTER", parent="P", merge=Merge.PARENT, repo="w", files=["src/a.py"])
    return claims


def test_a_claim_lost_to_a_rival_row_names_both_keys_their_modes_and_the_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = plan_of_two(tmp_path)
    claim = claims.runtime.claim

    def rival_first(lease: Lease, locks: list[FileLock], node: Node, expected: Any = None) -> Any:
        rival = claims.nodes.get_node("RIVAL")
        assert rival is not None
        assert claim(
            Lease(task_id="RIVAL", agent_id="b", session_id="s2", branch_name="tm/RIVAL"),
            [FileLock(domain="P", file_path="w:src", task_id="RIVAL")],
            rival.model_copy(update={"status": Status.IMPLEMENTING, "claimed_from": Status.READY}),
        )
        return claim(lease, locks, node, expected)

    monkeypatch.setattr(claims.runtime, "claim", rival_first)

    result = claims.start("WANTER", "agent-1", "s1")

    assert result.action == Action.BLOCKED
    assert result.reason == (
        "WANTER not started: w:src/a.py (exclusive) conflicts with RIVAL's w:src (exclusive) in P"
    )


def test_tm_run_list_shows_the_domain_path_scope_node_and_mode_a_claim_wrote(
    tmp_path: Path,
) -> None:
    claims = plan_of_two(tmp_path)
    assert claims.start("WANTER", "agent-1", "s1").action == Action.IMPLEMENT
    root = str(claims.root)

    listed = CliRunner().invoke(app, ["run", "list", "--json", "-C", root])
    table = CliRunner().invoke(app, ["run", "list", "-C", root])

    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.stdout)["locks"] == [
        {
            "domain": "P",
            "file_path": f"w:{path}",
            "scope": "",
            "task_id": "WANTER",
            "lock_type": "exclusive",
        }
        for path in ("WANTER.absent", "src/a.py")
    ]
    assert table.exit_code == 0, table.output
    header = next(line for line in table.stdout.splitlines() if "File Path" in line)
    assert [cell.strip() for cell in header.split("┃")[1:-1]] == [
        "Domain",
        "File Path",
        "Scope",
        "Node ID",
        "Mode",
    ]
    row = next(line for line in table.stdout.splitlines() if "WANTER" in line and "src" in line)
    assert [cell.strip() for cell in row.split("│")[1:-1]] == [
        "P",
        "w:src/a.py",
        "",
        "WANTER",
        "exclusive",
    ]


def test_a_claim_writes_a_scoped_key_s_file_and_scope_in_their_own_columns(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, repos=("w",), config=gated("w"))
    push_main(claims.root / "w", "src/a.py", "class Config:\n    pass\n")
    add(claims, "P", NodeKind.PLAN)
    add(claims, "WANTER", parent="P", merge=Merge.PARENT, repo="w", files=["src/a.py::Config"])
    assert claims.start("WANTER", "agent-1", "s1").action == Action.IMPLEMENT
    root = str(claims.root)

    listed = CliRunner().invoke(app, ["run", "list", "--json", "-C", root])
    table = CliRunner().invoke(app, ["run", "list", "-C", root])

    assert listed.exit_code == 0, listed.output
    assert {
        "domain": "P",
        "file_path": "w:src/a.py",
        "scope": "::Config",
        "task_id": "WANTER",
        "lock_type": "exclusive",
    } in json.loads(listed.stdout)["locks"]
    row = next(line for line in table.stdout.splitlines() if "src/a.py" in line)
    assert [cell.strip() for cell in row.split("│")[1:-1]] == [
        "P",
        "w:src/a.py",
        "::Config",
        "WANTER",
        "exclusive",
    ]
    snapshot = claims.snapshots.build()
    wanted = [
        LockKey(ScopeKey("w:src/a.py", "symbol", scope), LockType.EXCLUSIVE)
        for scope in (("Store",), ("Config", "load"))
    ]
    assert list(SnapshotBuilder.conflicts(wanted, "P", snapshot)) == ["w:src/a.py::Config.load"]
