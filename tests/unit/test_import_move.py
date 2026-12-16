import json
from pathlib import Path

from support.closing import closed_with_test
from support.leases import take_lease
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Lease
from taskmanager.core.status import Merge
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository

runner = CliRunner()


def _placed(root: Path) -> Path:
    first = {
        "spec": {"id": "S", "title": "S", "review": False, "fix": False},
        "plans": [
            {
                "id": "S-P1",
                "title": "P1",
                "tasks": [{"id": "S-P1-a", "title": "S-P1-a"}, {"id": "S-P1-b", "title": "S-P1-b"}],
            },
            {"id": "S-P2", "title": "P2", "tasks": [{"id": "S-P2-c", "title": "S-P2-c"}]},
            {"id": "S-P4", "title": "P4"},
        ],
    }
    code, stderr = _import(root, first)
    assert code == 0, stderr
    return root


def _import(root: Path, document: dict[str, object], *flags: str) -> tuple[int, str]:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    result = runner.invoke(app, ["import", "-f", str(path), "-C", str(root), *flags])
    return result.exit_code, result.stderr


def _repo(root: Path) -> NodeRepository:
    return NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))


def _recut() -> dict[str, object]:
    tasks = [
        {"id": "S-P1-a", "title": "a", "merge": "spec", "depends_on": ["S-P2-c"]},
        {"id": "S-P1-b", "title": "b", "merge": "spec", "depends_on": ["S-P1-a"]},
        {"id": "S-P2-c", "title": "c", "merge": "spec"},
    ]
    return {"spec": {"id": "S"}, "plans": [{"id": "S-P3", "title": "P3", "tasks": tasks}]}


def _tree(root: Path) -> dict[str, list[str]]:
    repo = _repo(root)
    return {
        n: repo.get_parent_ids(n)
        for n in ("S-P1-a", "S-P1-b", "S-P2-c", "S-P3", "S-P1", "S-P2", "S-P4")
        if repo.get_node(n)
    }


def test_move_re_cuts_unclaimed_tasks_under_a_new_plan_with_their_edges_and_flags(
    estate: Path,
) -> None:
    root = _placed(estate)

    code, stderr = _import(root, _recut(), "--move")

    assert code == 0, stderr
    repo = _repo(root)
    assert {n: repo.get_parent_ids(n) for n in ("S-P1-a", "S-P1-b", "S-P2-c")} == {
        "S-P1-a": ["S-P3"],
        "S-P1-b": ["S-P3"],
        "S-P2-c": ["S-P3"],
    }
    assert repo.get_children("S-P1") == [] and repo.get_children("S-P2") == []
    assert [repo.get_node(n).merge for n in ("S-P1-a", "S-P1-b", "S-P2-c")] == [Merge.SPEC] * 3
    assert repo.get_dependencies("S-P1-a") == ["S-P2-c"]
    assert repo.get_dependencies("S-P1-b") == ["S-P1-a"]


def test_a_plan_listed_under_another_spec_moves_with_move(estate: Path) -> None:
    root = _placed(estate)
    assert _import(root, {"spec": {"id": "S2", "title": "S2"}}, "--move")[0] == 0

    code, stderr = _import(root, {"spec": {"id": "S2"}, "plans": [{"id": "S-P4"}]}, "--move")

    assert code == 0, stderr
    assert _repo(root).get_parent_ids("S-P4") == ["S2"]


def test_without_move_the_refusal_names_move_beside_task_move(estate: Path) -> None:
    root = _placed(estate)
    before = _tree(root)

    code, stderr = _import(root, _recut())

    assert code != 0
    assert "tm task move" in stderr and "--move" in stderr
    assert _tree(root) == before


def test_a_claimed_node_refuses_the_whole_import_and_nothing_moves(estate: Path) -> None:
    root = _placed(estate)
    take_lease(
        RuntimeRepository(closed_with_test(DatabaseManager(root / ".taskmanager"))),
        Lease(task_id="S-P2-c", agent_id="a", session_id="s", branch_name="tm/S-P2-c"),
        [],
    )
    before = _tree(root)
    merges = [_repo(root).get_node(n).merge for n in ("S-P1-a", "S-P1-b", "S-P2-c")]

    code, stderr = _import(root, _recut(), "--move")

    assert code != 0
    assert "S-P2-c" in stderr and "live lease" in stderr
    assert _tree(root) == before
    assert _repo(root).get_node("S-P3") is None
    assert [_repo(root).get_node(n).merge for n in ("S-P1-a", "S-P1-b", "S-P2-c")] == merges


def test_a_move_the_checks_refuse_leaves_every_node_as_it_was(estate: Path) -> None:
    root = _placed(estate)
    elsewhere = {"id": "S3", "title": "S3", "frontmatter": {"merge_on": "release"}}
    assert _import(root, {"spec": elsewhere}, "--move")[0] == 0
    before = _tree(root)
    document = _recut()
    document["spec"] = {"id": "S3"}
    document["plans"].append({"id": "S-P4"})  # type: ignore[attr-defined]

    code, stderr = _import(root, document, "--move")

    assert code != 0
    assert "lands on" in stderr
    assert _tree(root) == before
    assert _repo(root).get_node("S-P3") is None


def test_a_node_under_the_parent_it_already_sits_under_is_untouched_by_move(
    estate: Path,
) -> None:
    root = _placed(estate)
    before = _repo(root).get_node("S-P1-a").model_dump(exclude={"updated_at"})

    code, stderr = _import(
        root,
        {
            "spec": {"id": "S"},
            "plans": [{"id": "S-P1", "tasks": [{"id": "S-P1-a", "title": "S-P1-a"}]}],
        },
        "--move",
    )

    assert code == 0, stderr
    repo = _repo(root)
    assert repo.get_parent_ids("S-P1-a") == ["S-P1"]
    assert repo.get_node("S-P1-a").model_dump(exclude={"updated_at"}) == before
    assert repo.get_parent_ids("S-P2-c") == ["S-P2"]
    assert _commands(root, "S-P1-a") == []


def _commands(root: Path, node_id: str) -> list[str]:
    ledger = LedgerRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    return [e.command for e in ledger.list_events(node_id) if "move" in e.command]


def test_a_task_listed_under_a_spec_is_still_refused_with_move(estate: Path) -> None:
    root = _placed(estate)

    code, stderr = _import(
        root, {"spec": {"id": "S"}, "tasks": [{"id": "S-P1-a", "title": "a"}]}, "--move"
    )

    assert code != 0
    assert "an import never moves" in stderr
    assert _repo(root).get_parent_ids("S-P1-a") == ["S-P1"]
