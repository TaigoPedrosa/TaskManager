import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.status import ConditionStage, FindingSource
from taskmanager.db.state_registry import applied_through
from taskmanager.engine import stores
from taskmanager.engine.archive import ARCHIVE_FILE, archive_path
from taskmanager.engine.stores import Store

STEP = "0005_merge_words"
CHECK = "true"
runner = CliRunner()


def invoke(*args: str, stdin: str | None = None) -> tuple[int, str]:
    done = runner.invoke(app, list(args), input=stdin)
    return done.exit_code, " ".join(done.output.split())


def document(stage: str) -> str:
    task = {
        "id": "S-P-a",
        "title": "a",
        "conditions": [{"needs": "staging up", "command": CHECK, "stage": stage}],
    }
    return json.dumps(
        {
            "spec": {"id": "S", "title": "S", "review": False, "fix": False},
            "plans": [{"id": "S-P", "title": "P", "tasks": [task]}],
        }
    )


def stored(estate: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(estate / ".taskmanager" / "state.db")) as conn:
        return conn.execute(sql).fetchall()


def test_the_stage_and_the_source_are_merge_in_the_enums() -> None:
    assert [s.value for s in ConditionStage] == ["claim", "merge"]
    assert FindingSource.MERGE.value == "merge"
    assert "LANDING" not in ConditionStage.__members__
    assert "LANDING" not in FindingSource.__members__


def test_a_merge_condition_is_added_by_the_cli_and_the_old_stage_gets_the_parsers_error(
    estate: Path,
) -> None:
    assert invoke("import", "-C", str(estate), stdin=document("claim"))[0] == 0
    add = ["task", "condition", "add", "S-P-a", "--needs", "up", "--command", CHECK]

    code, output = invoke(*add, "--stage", "merge", "-C", str(estate))
    assert code == 0, output
    assert stored(estate, "SELECT stage FROM node_conditions ORDER BY idx") == [
        ("claim",),
        ("merge",),
    ]

    code, output = invoke(*add, "--stage", "landing", "-C", str(estate))
    assert code == 2
    assert "Invalid value" in output
    assert "merge" in output


def test_an_import_document_holds_a_merge_stage_and_refuses_the_old_one(estate: Path) -> None:
    code, output = invoke("import", "-C", str(estate), stdin=document("merge"))
    assert code == 0, output
    assert stored(estate, "SELECT stage FROM node_conditions") == [("merge",)]

    code, output = invoke("import", "-C", str(estate), stdin=document("landing"))
    assert code != 0
    assert "landing" in output


def test_the_migration_reads_merge_where_a_condition_stage_and_a_finding_source_said_landing(
    estate: Path,
) -> None:
    assert invoke("import", "-C", str(estate), stdin=document("merge"))[0] == 0
    db_file = estate / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
            "VALUES ('S-P-a', 1, 'merge', 'blocking', 'merge', 'red at the tip')"
        )
        conn.execute(
            "INSERT INTO node_relations (source_id, target_id, relation_type, stage) "
            "VALUES ('S-P-a', 'S-P', 'depends_on', 'merge')"
        )
        conn.commit()
        without_step(conn, STEP)
        conn.commit()
        assert conn.execute("SELECT stage FROM node_conditions").fetchall() == [("landing",)]
        assert conn.execute("SELECT source FROM node_findings").fetchall() == [("landing",)]
        assert conn.execute(
            "SELECT stage FROM node_relations WHERE stage <> 'claim'"
        ).fetchall() == [("landing",)]
        revs = conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall()

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    with closing(sqlite3.connect(db_file)) as conn:
        assert applied_through(conn, STEP)
        assert conn.execute("SELECT stage FROM node_conditions").fetchall() == [("merge",)]
        assert conn.execute("SELECT source FROM node_findings").fetchall() == [("merge",)]
        assert conn.execute(
            "SELECT stage FROM node_relations WHERE stage <> 'claim'"
        ).fetchall() == [("merge",)]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE node_conditions SET stage = 'landing'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE node_findings SET source = 'landing'")
        assert conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall() == revs
        conn.execute("UPDATE node_findings SET answer = 'x'")
        assert conn.execute("SELECT rev FROM nodes WHERE id = 'S-P-a'").fetchone()[0] == (
            dict(revs)["S-P-a"] + 1
        )


def test_a_restore_of_the_format_before_reads_landing_as_merge(tmp_path: Path) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    spec = {"id": "S", "kind": "spec", "title": "S", "status": "READY"}
    plan = {"id": "S-P", "kind": "plan", "title": "P", "status": "READY"}
    task = {
        "id": "S-P-a",
        "kind": "task",
        "title": "a",
        "status": "READY",
        "depends_on": [{"id": "D1", "stage": "landing"}],
        "conditions": [{"needs": "up", "command": CHECK, "stage": "landing"}],
        "findings": [
            {"number": 1, "source": "landing", "severity": "blocking", "at": "x", "breaks": "y"},
            {
                "number": 2,
                "source": "landing",
                "severity": "blocking",
                "at": "landing",
                "breaks": "z",
            },
            {"number": 3, "source": "review", "severity": "minor", "at": "landing", "breaks": "w"},
        ],
    }
    decision = {"id": "D1", "kind": "decision", "title": "q", "status": "OPEN"}
    (old / "_decisions.json").write_text(json.dumps({"decisions": [decision]}))
    (old / "_spec-S.json").write_text(
        json.dumps({"spec": spec, "plans": [{**plan, "tasks": [task]}]})
    )
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(old), "-C", str(fresh))

    assert code == 0, output
    assert stored(fresh, "SELECT stage FROM node_conditions") == [("merge",)]
    assert stored(fresh, "SELECT source, at FROM node_findings ORDER BY number") == [
        ("merge", "x"),
        ("merge", "merge"),
        ("review", "landing"),
    ]
    assert stored(fresh, "SELECT stage FROM node_relations WHERE source_id = 'S-P-a'") == [
        ("merge",)
    ]


def test_a_restored_older_archive_holds_its_landing_stages_and_sources_as_merge(
    tmp_path: Path, estate: Path
) -> None:
    stores.ensure(estate, Store.archive)
    with closing(sqlite3.connect(archive_path(estate))) as conn:
        for node in ("A", "B"):
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status) VALUES (?, 'task', ?, 'READY')",
                (node, node),
            )
        conn.execute(
            "INSERT INTO node_conditions (node_id, idx, needs, command, stage) "
            "VALUES ('A', 1, 'up', 'true', 'merge')"
        )
        conn.execute(
            "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
            "VALUES ('A', 1, 'merge', 'blocking', 'x', 'y'), ('A', 2, 'merge', 'blocking', "
            "'landing', 'z'), ('A', 3, 'review', 'minor', 'landing', 'w')"
        )
        conn.execute(
            "INSERT INTO node_relations (source_id, target_id, relation_type, stage) "
            "VALUES ('A', 'B', 'depends_on', 'merge')"
        )
        conn.execute(
            "INSERT INTO external_relations (source_id, target_id, relation_type, stage) "
            "VALUES ('A', 'OUT', 'depends_on', 'merge')"
        )
        conn.commit()
        without_step(conn, STEP)
        conn.commit()
    old = tmp_path / "old"
    old.mkdir()
    (old / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    shutil.copyfile(archive_path(estate), old / ARCHIVE_FILE)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(old), "-C", str(fresh))

    assert code == 0, output
    with closing(sqlite3.connect(archive_path(fresh))) as conn:
        assert conn.execute("SELECT stage FROM node_conditions").fetchall() == [("merge",)]
        assert conn.execute("SELECT source, at FROM node_findings ORDER BY number").fetchall() == [
            ("merge", "x"),
            ("merge", "merge"),
            ("review", "landing"),
        ]
        assert conn.execute("SELECT stage FROM node_relations").fetchall() == [("merge",)]
        assert conn.execute("SELECT stage FROM external_relations").fetchall() == [("merge",)]
