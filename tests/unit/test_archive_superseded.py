import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from support.closing import closed_with_test
from test_estate import copy_stores, fast_templates  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import archive_path, archived_repo
from taskmanager.engine.snapshot import SnapshotBuilder, display_view, replacement

runner = CliRunner()


def tm(root: Path, *args: str):  # type: ignore[no-untyped-def]
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> str:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res.stdout


def build(root: Path, spec: str) -> None:
    ok(root, "spec", "add", spec, "--slug", spec, "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", spec, "--slug", "P")
    ok(
        root,
        *("task", "add", "t", "--plan", f"{spec}-P", "--slug", "t"),
        *("--set", 'declared_files=["a.py"]'),
    )


def finish(root: Path, *nodes: str) -> None:
    marks = ", ".join("?" for _ in nodes)
    db = closed_with_test(DatabaseManager(root / ".taskmanager"))
    with db.get_state_connection() as conn:
        conn.execute(f"UPDATE nodes SET status = 'DONE' WHERE id IN ({marks})", nodes)
        conn.commit()


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    copy_stores(tmp_path / ".taskmanager")
    build(tmp_path, "OLD")
    build(tmp_path, "NEW")
    ok(tmp_path, "task", "supersede", "OLD-P-t", "NEW-P-t")
    finish(tmp_path, "OLD", "OLD-P")
    return tmp_path


def pending(root: Path) -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect(archive_path(root))) as conn:
        return list(
            conn.execute("SELECT source_id, target_id, relation_type FROM external_relations")
        )


def test_a_superseded_spec_archives_while_its_superseder_is_ready(root: Path) -> None:
    ok(root, "spec", "archive", "OLD")

    rendered = ok(root, "render", "OLD-P-t", "--archived")
    assert "Superseded by NEW-P-t\n" in rendered
    assert "Superseded by NEW-P-t (" not in rendered
    assert pending(root) == [("NEW-P-t", "OLD-P-t", "supersedes")]


def test_archiving_the_superseder_later_makes_the_edge_an_archive_node_relation(
    root: Path,
) -> None:
    ok(root, "spec", "archive", "OLD")
    finish(root, "NEW", "NEW-P", "NEW-P-t")

    ok(root, "spec", "archive", "NEW")

    assert pending(root) == []
    assert "Superseded by NEW-P-t (" in ok(root, "render", "OLD-P-t", "--archived")


def test_a_hot_node_depending_on_a_superseded_node_does_not_block_its_archive(root: Path) -> None:
    build(root, "HOT")
    ok(root, "task", "depends", "HOT-P-t", "--add", "OLD-P-t")

    ok(root, "spec", "archive", "OLD")


def test_replacement_stops_at_a_successor_the_cold_store_does_not_hold(root: Path) -> None:
    ok(root, "spec", "archive", "OLD")
    repo = archived_repo(root)
    closed_with_test(repo.db)
    snapshot = SnapshotBuilder(repo, RuntimeRepository(repo.db), JobRepository(repo.db)).build()

    assert replacement(snapshot.graph_data(), "OLD-P-t") == "NEW-P-t"
    assert display_view(repo).superseded_by("OLD-P-t") == {"id": "NEW-P-t", "status": ""}
