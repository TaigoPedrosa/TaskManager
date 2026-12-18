import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from import_seed import seed_import
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import stores
from taskmanager.engine.stores import Store

runner = CliRunner()
RAN_AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
TABLES = (
    "nodes",
    "node_sections",
    "node_relations",
    "node_verifications",
    "node_conditions",
    "node_findings",
    "node_notes",
    "verification_results",
    "jobs",
)
# Each store numbers these rows for itself.
NUMBERED = frozenset({"node_verifications", "verification_results"})


class Stopped(Exception):
    pass


def tm(root: Path, *args: str) -> str:
    done = runner.invoke(app, [*args, "-C", str(root)])
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done.stdout


def hot(root: Path) -> Path:
    return root / ".taskmanager" / "state.db"


def audit(root: Path) -> Path:
    return root / ".taskmanager" / "audit.db"


def cold(root: Path) -> Path:
    return root / ".taskmanager" / "archive.db"


def rows(db: Path, table: str) -> list[tuple[object, ...]]:
    """Every row of `table` but its `rev`, which moves with each insert beneath a node, and the
    id of a row each store numbers for itself."""
    skipped = {"rev", "id"} if table in NUMBERED else {"rev"}
    with closing(sqlite3.connect(db)) as conn:
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})") if c[1] not in skipped]
        return conn.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY 1, 2, 3").fetchall()


def snapshot(db: Path) -> dict[str, list[tuple[object, ...]]]:
    return {table: rows(db, table) for table in TABLES}


def emptied() -> dict[str, list[tuple[object, ...]]]:
    return {table: [] for table in TABLES}


def events(db: Path, ids: list[str]) -> list[tuple[object, ...]]:
    """The ledger rows of `ids` and of their sections, in order, without the id each store
    numbers for itself."""
    with closing(sqlite3.connect(db)) as conn:
        found = conn.execute(
            "SELECT timestamp, actor_id, command, target_id, payload_json, diff_json "
            "FROM ledger_events ORDER BY id"
        ).fetchall()
    return [row for row in found if str(row[3]).split(":")[0] in ids]


def depends_on(db: Path, table: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            f"SELECT source_id, target_id FROM {table} WHERE relation_type = 'depends_on' "
            "ORDER BY 1, 2"
        ).fetchall()


def spec(root: Path, slug: str) -> list[str]:
    """A spec holding a plan holding a task, and their ids."""
    plan, task = f"{slug}-P", f"{slug}-P-T"
    tm(root, "spec", "add", f"Spec {slug}", "--slug", slug)
    tm(root, "plan", "add", "Plan", "--spec", slug, "--slug", "P")
    tm(root, "task", "add", "Task", "--plan", plan, "--slug", "T")
    return [slug, plan, task]


def abandon(root: Path, ids: list[str]) -> None:
    """Abandons the task, which rolls its plan and spec up to ABANDONED."""
    tm(root, "task", "abandon", ids[-1], "--note", "dropped")


def rich_spec(root: Path, slug: str) -> list[str]:
    """A finished spec holding a record of every kind a subtree carries, an answered decision
    that blocks only its task among them, and the ids of its nodes."""
    ids = spec(root, slug)
    task = ids[-1]
    tm(root, "section", "set", f"{slug}:context", "why it exists")
    tm(root, "section", "set", f"{task}:brief", "what it builds")
    tm(root, "verify", "add", task, "--type", "file_exists", "--target", "a.py")
    tm(root, "task", "condition", "add", task, "--needs", "a host", "--command", "true")
    raised = tm(root, "decision", "add", "Build it?", "--option", "go|Go|", "--blocks", task)
    decision = raised.split("Raised decision ")[1].split()[0]
    tm(root, "decision", "answer", decision, "--option", "go")
    finding = {"number": 1, "severity": "blocking", "at": "a.py:f", "breaks": "drops a row"}
    note = {"number": 1, "text": "a note"}
    document = {"plans": [{"id": ids[1], "tasks": [{"id": task, "findings": [finding]}]}]}
    seed_import(root, document)
    seed_import(root, {"plans": [{"id": ids[1], "tasks": [{"id": task, "notes": [note]}]}]})
    with DatabaseManager(root / ".taskmanager") as db:
        nodes = NodeRepository(db)
        [row] = nodes.get_verifications(task)
        result = VerificationRecord(
            node_id=task,
            row_key=row.row_key,
            commit_sha="c0ffee1234567",
            on_own_branch=True,
            passed=True,
            timed_out=False,
            ran_at=RAN_AT,
            ran_by="cli",
        )
        nodes.add_verification_results([result])
        JobRepository(db).create(
            Job(
                kind=JobKind.MERGE,
                node_id=task,
                repo="core",
                target="main",
                state=JobState.SUCCEEDED,
                started_at=RAN_AT,
                ended_at=RAN_AT,
            )
        )
    abandon(root, ids)
    return [*ids, decision]


def test_archive_and_unarchive_run_one_move_and_keep_every_row(estate: Path) -> None:
    cold(estate).unlink()
    ids = rich_spec(estate, "S")
    before = snapshot(hot(estate))
    history = events(audit(estate), ids)
    assert all(before.values())

    tm(estate, "spec", "archive", "S")

    assert snapshot(hot(estate)) == emptied()
    assert snapshot(cold(estate)) == before
    assert events(cold(estate), ids) == history

    tm(estate, "spec", "unarchive", "S")

    assert snapshot(hot(estate)) == before
    assert snapshot(cold(estate)) == emptied()
    restored = events(audit(estate), ids)
    assert restored[:-1] == history
    assert restored[-1][2:4] == ("unarchive", "S")
    assert events(cold(estate), ids) == []


def test_a_move_carries_the_subtrees_section_ledger_rows(estate: Path) -> None:
    ids = spec(estate, "S")
    tm(estate, "section", "set", "S-P-T:brief", "what it builds")
    abandon(estate, ids)
    history = events(audit(estate), ids)
    assert ("section_set", "S-P-T:brief") in [row[2:4] for row in history]

    tm(estate, "spec", "archive", "S")

    assert events(audit(estate), ids) == []
    assert events(cold(estate), ids) == history

    left = ("2026-12-01 09:30:00", "tm", "section_set", "S-P-T:context", "{}", "{}")
    with closing(sqlite3.connect(audit(estate))) as conn:
        conn.execute(
            "INSERT INTO ledger_events "
            "(timestamp, actor_id, command, target_id, payload_json, diff_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            left,
        )
        conn.commit()
    tm(estate, "spec", "unarchive", "S")

    hot_rows = events(audit(estate), ids)
    assert hot_rows.count(left) == 1
    assert events(cold(estate), ids) == []

    tm(estate, "spec", "archive", "S")

    assert events(audit(estate), ids) == []
    assert left in events(cold(estate), ids)


def specs_a_depending_on_b(root: Path) -> None:
    a, b = spec(root, "A"), spec(root, "B")
    tm(root, "task", "depends", "A", "--add", "B")
    abandon(root, a)
    abandon(root, b)


def test_an_edge_across_two_stores_waits_in_the_cold_stores_external_relations(
    estate: Path,
) -> None:
    specs_a_depending_on_b(estate)

    tm(estate, "spec", "archive", "A")

    assert depends_on(cold(estate), "external_relations") == [("A", "B")]
    assert depends_on(cold(estate), "node_relations") == []
    assert depends_on(hot(estate), "node_relations") == []


def test_an_edge_becomes_a_node_relation_once_both_ends_share_a_store(estate: Path) -> None:
    specs_a_depending_on_b(estate)
    tm(estate, "spec", "archive", "A")

    tm(estate, "spec", "archive", "B")

    assert depends_on(cold(estate), "node_relations") == [("A", "B")]
    assert depends_on(cold(estate), "external_relations") == []

    tm(estate, "spec", "unarchive", "A")

    assert depends_on(cold(estate), "external_relations") == [("A", "B")]
    assert depends_on(cold(estate), "node_relations") == []
    assert depends_on(hot(estate), "node_relations") == []


@pytest.mark.parametrize("commits", [1, 2])
def test_a_move_stopped_after_any_commit_is_finished_by_running_the_verb_again(
    estate: Path, monkeypatch: pytest.MonkeyPatch, commits: int
) -> None:
    ids = rich_spec(estate, "S")
    before = snapshot(hot(estate))
    history = events(audit(estate), ids)

    def stop(*_: object) -> None:
        raise Stopped

    with monkeypatch.context() as patch:
        patch.setattr(stores, "_STEPS", (*stores._STEPS[:commits], stop))
        stopped = runner.invoke(app, ["spec", "archive", "S", "-C", str(estate)])

    assert isinstance(stopped.exception, Stopped)
    assert snapshot(cold(estate)) == before
    assert events(audit(estate), ids) == ([] if commits == 2 else history)
    assert snapshot(hot(estate)) == before
    assert '"id": "S-P-T"' in tm(estate, "task", "get", "S-P-T", "--json")

    tm(estate, "spec", "archive", "S")

    assert snapshot(hot(estate)) == emptied()
    assert snapshot(cold(estate)) == before
    assert events(cold(estate), ids) == history
    assert events(audit(estate), ids) == []


def test_a_spec_held_by_both_stores_with_different_created_at_is_refused_and_nothing_moves(
    estate: Path,
) -> None:
    ids = rich_spec(estate, "S")
    stores.copy(estate, "S", Store.hot, Store.archive)
    with closing(sqlite3.connect(cold(estate))) as conn:
        conn.execute("UPDATE nodes SET created_at = '2020-01-01 00:00:00' WHERE id = 'S'")
        conn.commit()
    stored = {db: snapshot(db) for db in (hot(estate), cold(estate))}
    ledgers = {db: events(db, ids) for db in (audit(estate), cold(estate))}

    refused = runner.invoke(app, ["spec", "archive", "S", "-C", str(estate)])

    assert refused.exit_code == 1
    assert "'S' names a different spec in the destination: nothing was moved" in refused.stderr
    assert {db: snapshot(db) for db in stored} == stored
    assert {db: events(db, ids) for db in ledgers} == ledgers
