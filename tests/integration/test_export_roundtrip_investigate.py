"""A node's investigation count and where a failed one resumes survive export, restore and import, and
every write that moves a node off FAILED stores it with no resume_at."""

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from integration.flow_estate import initialised, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.core.lifecycle import Cycle
from taskmanager.core.status import Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import apply_cycle

runner = CliRunner()


def nodes(root: Path) -> NodeRepository:
    return NodeRepository(DatabaseManager(root / ".taskmanager"))


def seeded(root: Path) -> tuple[str, str]:
    """A failed task due an investigation back to REVIEWED, and a ready one investigated twice
    before."""
    initialised(root)
    ops = create_container(root).get(Operations)
    spec = ops.add_spec("S", slug="S1", review=False, fix=False)
    plan = ops.add_plan("P", spec, slug="P1")
    failed = ops.add_task("failed", plan, slug="f")
    again = ops.add_task("again", plan, slug="r")
    repo = nodes(root)
    for node_id, cycle in (
        (
            failed,
            Cycle(status=Status.FAILED, outcome=Outcome.MERGE_FAILED, resume_at=Status.REVIEWED),
        ),
        (again, Cycle(status=Status.READY, investigations=2)),
    ):
        node = repo.get_node(node_id)
        assert node is not None
        repo.save_node(apply_cycle(node, cycle).checked())
    return failed, again


def exported(root: Path, out: Path) -> dict[str, Any]:
    res = runner.invoke(app, ["export", str(out), "-C", str(root)])
    assert res.exit_code == 0, res.output
    tasks = json.loads((out / "S1-P1.json").read_text())["plans"][0]["tasks"]
    return {t["id"]: t for t in tasks}


def restored(export: Path, root: Path) -> NodeRepository:
    root.mkdir()
    res = runner.invoke(app, ["restore", str(export), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return nodes(root)


def investigation(repo: NodeRepository, node_id: str) -> tuple[int, Status | None]:
    node = repo.get_node(node_id)
    assert node is not None
    return node.investigations, node.resume_at


def test_export_writes_a_nodes_investigation_count_and_where_it_resumes(
    tmp_path: Path,
) -> None:
    failed, again = seeded(tmp_path / "src")
    tasks = exported(tmp_path / "src", tmp_path / "e")
    assert (tasks[failed]["investigations"], tasks[failed]["resume_at"]) == (0, "REVIEWED")
    assert (tasks[again]["investigations"], tasks[again]["resume_at"]) == (2, None)
    assert json.loads((tmp_path / "e" / "_format.json").read_text())["version"] == 7


def test_restore_keeps_a_nodes_investigation_count_and_where_it_resumes(
    tmp_path: Path,
) -> None:
    failed, again = seeded(tmp_path / "src")
    exported(tmp_path / "src", tmp_path / "e")

    repo = restored(tmp_path / "e", tmp_path / "fresh")

    assert investigation(repo, failed) == (0, Status.REVIEWED)
    assert investigation(repo, again) == (2, None)


def test_a_version_6_export_restores_with_no_investigation_and_no_resume_at(
    tmp_path: Path,
) -> None:
    failed, again = seeded(tmp_path / "src")
    out = tmp_path / "e"
    exported(tmp_path / "src", out)
    (out / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 6}))
    plan_doc = out / "S1-P1.json"
    document = json.loads(plan_doc.read_text())
    for task in document["plans"][0]["tasks"]:
        del task["investigations"], task["resume_at"]
    plan_doc.write_text(json.dumps(document))

    repo = restored(out, tmp_path / "fresh")

    assert investigation(repo, failed) == (0, None)
    assert investigation(repo, again) == (0, None)


def test_import_stores_an_investigation_and_a_reimport_omitting_it_keeps_it(
    tmp_path: Path,
) -> None:
    root = tmp_path / "estate"
    failed, again = seeded(root)
    document = tmp_path / "doc.json"

    def imported(task: dict[str, Any]) -> None:
        plan = {"id": "S1-P1", "title": "P", "tasks": [task]}
        document.write_text(json.dumps({"plans": [plan]}))
        res = runner.invoke(app, ["import", "-f", str(document), "-C", str(root)])
        assert res.exit_code == 0, res.output

    imported({"id": again, "title": "again", "investigations": 0})
    imported({"id": failed, "title": "failed", "investigations": 3, "resume_at": "FIXED"})
    assert investigation(nodes(root), again) == (0, None)
    assert investigation(nodes(root), failed) == (3, Status.FIXED)

    imported({"id": failed, "title": "renamed"})
    assert investigation(nodes(root), failed) == (3, Status.FIXED)


def test_import_stating_a_status_out_of_failed_drops_where_it_resumed(tmp_path: Path) -> None:
    root = tmp_path / "estate"
    failed, _ = seeded(root)
    document = tmp_path / "doc.json"
    plan = {"id": "S1-P1", "title": "P", "tasks": [{"id": failed, "status": "READY"}]}
    document.write_text(json.dumps({"plans": [plan]}))

    res = runner.invoke(app, ["import", "-f", str(document), "-C", str(root)])

    assert res.exit_code == 0, res.output
    assert investigation(nodes(root), failed) == (0, None)


def stored_resume_at(root: Path, node_id: str) -> str | None:
    # Read raw: get_node validates the row, which would drop a resume_at a writer left behind.
    with DatabaseManager(root / ".taskmanager").get_state_connection() as conn:
        row = conn.execute("SELECT resume_at FROM nodes WHERE id = ?", (node_id,)).fetchone()
    assert row is not None
    return row[0]


@pytest.mark.parametrize(
    "verb",
    [
        ["supersede", "{failed}", "{again}"],
        ["reset", "{failed}", "--to", "READY", "--note", "repair"],
        ["defer", "{failed}", "--note", "later"],
        ["abandon", "{failed}", "--note", "dropped"],
        ["reopen", "{failed}", "--note", "retry"],
    ],
    ids=["supersede", "reset", "defer", "abandon", "reopen"],
)
def test_a_verb_moving_a_node_off_failed_stores_no_resume_at(
    tmp_path: Path, verb: list[str]
) -> None:
    failed, again = seeded(tmp_path)
    argv = [arg.format(failed=failed, again=again) for arg in verb]

    res = runner.invoke(app, ["task", *argv, "-C", str(tmp_path)])

    assert res.exit_code == 0, res.output
    assert stored_resume_at(tmp_path, failed) is None


@pytest.mark.parametrize(
    "task",
    [
        {"id": "{failed}", "status": "READY", "resume_at": "FIXED"},
        {"id": "{again}", "resume_at": "FIXED"},
    ],
    ids=["stating-a-status-off-failed", "onto-a-node-off-failed"],
)
def test_an_import_stores_no_resume_at_on_a_node_off_failed(
    tmp_path: Path, task: dict[str, str]
) -> None:
    root = tmp_path / "estate"
    failed, again = seeded(root)
    task = {k: v.format(failed=failed, again=again) for k, v in task.items()}
    document = tmp_path / "doc.json"
    document.write_text(json.dumps({"plans": [{"id": "S1-P1", "title": "P", "tasks": [task]}]}))

    res = runner.invoke(app, ["import", "-f", str(document), "-C", str(root)])

    assert res.exit_code == 0, res.output
    assert stored_resume_at(root, task["id"]) is None
