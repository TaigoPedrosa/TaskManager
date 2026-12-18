import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from support.schemas import without_step
from test_state_migration_10 import schema_9_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.status import DisplayStatus, Phase, Status
from taskmanager.db import schema
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.state_registry import applied_through, steps
from taskmanager.engine import stores
from taskmanager.engine.archive import ARCHIVE_FILE, archive_path
from taskmanager.engine.stores import Store
from taskmanager.web.app import create_app

STEP = "0005_merge_words"
runner = CliRunner()


def invoke(*args: str) -> tuple[int, str]:
    done = runner.invoke(app, list(args))
    return done.exit_code, " ".join(done.output.split())


def stored_before_the_step(db_file: Path, *, lease: bool) -> None:
    """`db_file` taken back to the schema before the step, holding a COMPLETED node and, with
    `lease`, a live lease on another."""
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, on_target) "
            "VALUES ('DONE-1', 'task', 'done', 'COMPLETED', 1)"
        )
        if lease:
            conn.execute(
                "INSERT INTO nodes (id, kind, title, status, claimed_from) "
                "VALUES ('T', 'task', 'T', 'IMPLEMENTING', 'READY')"
            )
            conn.execute(
                "INSERT INTO leases (task_id, agent_id, session_id, worktree_path, branch_name, "
                "acquired_at, last_heartbeat, ttl_seconds, action, model, token) "
                "VALUES ('T', 'agent', 's', '/wt/T', 'tm/T', ?, ?, 3600, 'implement', "
                "'standard', 'tok')",
                (datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S"),) * 2,
            )
        conn.commit()


def test_the_end_state_is_done_in_every_status_enum() -> None:
    assert Status.DONE.value == "DONE"
    assert Phase.DONE.value == "DONE"
    assert DisplayStatus.DONE.value == "DONE"
    for enum in (Status, Phase, DisplayStatus):
        assert "COMPLETED" not in enum.__members__
    assert "LANDED" not in {s.value for s in Status}


def test_the_migration_reads_done_where_a_completed_node_was_and_keeps_a_live_lease_whole(
    estate: Path,
) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    stored_before_the_step(db_file, lease=True)
    with closing(sqlite3.connect(db_file)) as conn:
        lease = conn.execute("SELECT * FROM leases").fetchall()
        revs = conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall()

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    assert f"state.db took the state step {STEP}" in output
    with closing(sqlite3.connect(db_file)) as conn:
        assert applied_through(conn, STEP)
        assert conn.execute("SELECT status FROM nodes WHERE id = 'DONE-1'").fetchone() == ("DONE",)
        assert conn.execute("SELECT * FROM leases").fetchall() == lease
        assert conn.execute("SELECT id, rev FROM nodes ORDER BY id").fetchall() == revs
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE nodes SET status = 'COMPLETED' WHERE id = 'DONE-1'")
        conn.execute("UPDATE nodes SET priority = 7 WHERE id = 'DONE-1'")
        assert conn.execute("SELECT rev FROM nodes WHERE id = 'DONE-1'").fetchone()[0] == (
            dict(revs)["DONE-1"] + 1
        )


def test_the_migration_rewrites_an_archived_completed_node_and_raises_no_decision(
    estate: Path,
) -> None:
    stores.ensure(estate, Store.archive)
    stored_before_the_step(archive_path(estate), lease=False)
    before = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager"))).list_nodes()

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    assert f"archive.db took the state step {STEP}" in output
    with closing(sqlite3.connect(archive_path(estate))) as conn:
        assert conn.execute("SELECT status FROM nodes").fetchall() == [("DONE",)]
    after = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager"))).list_nodes()
    assert [n.id for n in after] == [n.id for n in before]


def test_the_frozen_status_checks_are_the_text_the_enum_built_before_done() -> None:
    cycle = (
        "'READY', 'IMPLEMENTING', 'IMPLEMENTED', 'REVIEWING', 'REVIEWED', 'FIXING', 'FIXED', "
        "'MERGING', 'INVESTIGATING', 'LANDED', 'COMPLETED', 'FAILED', 'DEFERRED', 'ABANDONED', "
        "'SUPERSEDED'"
    )
    decision = "'OPEN', 'ANSWERED', 'WITHDRAWN'"

    def check(statuses: str) -> str:
        return (
            f"CHECK ((kind = 'decision' AND status IN ({decision})) "
            f"OR (kind <> 'decision' AND status IN ({statuses})))"
        )

    assert schema._NODE_STATUS_CHECK == check(cycle)
    assert schema._NODE_STATUS_CHECK_V10 == check(cycle.replace("'INVESTIGATING', ", ""))
    assert "COMPLETED" in schema._NODES_BODY_SQL_V12
    assert "'DONE'" not in schema._NODES_BODY_SQL_V12


def test_an_estate_below_schema_10_migrates_through_the_frozen_checks_to_every_step(
    tmp_path: Path,
) -> None:
    schema_9_estate(tmp_path)

    code, output = invoke("db", "migrate", "-C", str(tmp_path))

    assert code == 0, output
    with closing(sqlite3.connect(tmp_path / ".taskmanager" / "state.db")) as conn:
        assert applied_through(conn, steps()[-1].name)
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'nodes'").fetchone()[0]
    assert "'DONE'" in sql and "'COMPLETED'" not in sql


def write_export(directory: Path, version: int, status: str) -> None:
    directory.mkdir()
    (directory / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": version})
    )
    spec = {"id": "OLD", "kind": "spec", "title": "OLD", "status": status}
    (directory / "_spec-OLD.json").write_text(json.dumps({"spec": spec}))


def stored_status(root: Path, node_id: str) -> str:
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn:
        return str(conn.execute("SELECT status FROM nodes WHERE id = ?", (node_id,)).fetchone()[0])


def test_an_export_names_its_format_9_and_a_restore_reads_completed_of_the_format_before(
    tmp_path: Path,
) -> None:
    write_export(tmp_path / "old", 8, "COMPLETED")
    first = tmp_path / "first"
    first.mkdir()

    code, output = invoke("restore", str(tmp_path / "old"), "-C", str(first))

    assert code == 0, output
    assert stored_status(first, "OLD") == "DONE"
    assert invoke("export", str(tmp_path / "new"), "-C", str(first))[0] == 0
    assert json.loads((tmp_path / "new" / "_format.json").read_text())["version"] == 9
    assert json.loads((tmp_path / "new" / "_spec-OLD.json").read_text())["spec"]["status"] == "DONE"


def test_a_restored_older_archive_holds_its_completed_nodes_as_done(
    tmp_path: Path, estate: Path
) -> None:
    stores.ensure(estate, Store.archive)
    stored_before_the_step(archive_path(estate), lease=False)
    old = tmp_path / "old"
    old.mkdir()
    (old / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    shutil.copyfile(archive_path(estate), old / ARCHIVE_FILE)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(old), "-C", str(fresh))

    assert code == 0, output
    with closing(sqlite3.connect(archive_path(fresh))) as conn:
        assert conn.execute("SELECT status FROM nodes").fetchall() == [("DONE",)]


@pytest.mark.parametrize(
    "args",
    [
        ["task", "reset", "T", "--to", "COMPLETED"],
        ["task", "list", "--status", "COMPLETED"],
        ["task", "list", "--state", "COMPLETED"],
    ],
)
def test_the_old_name_is_refused_as_input_with_the_parsers_error(
    estate: Path, args: list[str]
) -> None:
    code, output = invoke(*args, "-C", str(estate))

    assert code == 2
    assert "Invalid value" in output
    assert "DONE" in output


def test_ledger_rows_say_done_after_the_step_and_keep_each_nodes_completion_time(
    estate: Path,
) -> None:
    assert invoke("spec", "add", "S", "--slug", "S1", "-C", str(estate))[0] == 0
    assert invoke("plan", "add", "P", "--spec", "S1", "--slug", "P1", "-C", str(estate))[0] == 0
    assert invoke("task", "add", "a", "--plan", "S1-P1", "--slug", "a", "-C", str(estate))[0] == 0
    node = "S1-P1-a"
    git = ["git", "-C", str(estate), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    for branch in (f"tm/{node}", "tm/S1-P1"):
        subprocess.run([*git, "branch", branch], check=True)
    code, output = invoke("task", "update", node, "--repo", ".", "-C", str(estate))
    assert code == 0, output
    code, output = invoke("task", "reset", node, "--to", "DONE", "--note", "x", "-C", str(estate))
    assert code == 0, output
    taskmanager = estate / ".taskmanager"
    ledger = LedgerRepository(closed_with_test(DatabaseManager(taskmanager)))
    completed = ledger.completed_at([node])
    assert node in completed
    audit = taskmanager / "audit.db"
    with closing(sqlite3.connect(audit)) as conn:
        conn.execute(
            "UPDATE ledger_events SET payload_json = replace(payload_json, '\"DONE\"', "
            "'\"COMPLETED\"')"
        )
        conn.commit()
    stored_before_the_step(taskmanager / "state.db", lease=False)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    with closing(sqlite3.connect(audit)) as conn:
        rows = conn.execute("SELECT payload_json FROM ledger_events").fetchall()
    assert rows
    assert not [r for (r,) in rows if "COMPLETED" in r]
    fresh = LedgerRepository(closed_with_test(DatabaseManager(taskmanager)))
    assert fresh.completed_at([node]) == completed


def test_restored_archive_ledger_says_done_in_its_events_and_completion_time(
    tmp_path: Path, estate: Path
) -> None:
    stores.ensure(estate, Store.archive)
    with closing(sqlite3.connect(archive_path(estate))) as conn:
        without_step(conn, STEP)
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, on_target) "
            "VALUES ('OLD', 'spec', 'old', 'COMPLETED', 1)"
        )
        conn.execute(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES ('2026-01-01 00:00:00', 'a', 'rollup', 'OLD', "
            "'{\"to\": \"COMPLETED\"}', '{}')"
        )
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
        payloads = conn.execute(
            "SELECT payload_json FROM ledger_events WHERE target_id = 'OLD'"
        ).fetchall()
    assert [json.loads(p) for (p,) in payloads] == [{"to": "DONE"}]
    with TestClient(create_app(fresh)) as client:
        events = client.get("/api/events").json()["events"]
    rolled = [e for e in events if e["cmd"] == "rollup" and e["node"] == "OLD"]
    assert [(e["title"], e["state"]) for e in rolled] == [("Rolled up to DONE", "done")]
    code, output = invoke("spec", "unarchive", "OLD", "-C", str(fresh))
    assert code == 0, output
    ledger = LedgerRepository(closed_with_test(DatabaseManager(fresh / ".taskmanager")))
    assert ledger.completed_at(["OLD"]) == {"OLD": datetime(2026, 1, 1, tzinfo=UTC)}


def test_the_ledger_rewrite_reaches_a_status_nested_in_a_list_and_leaves_other_rows() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(schema.LEDGER_SCHEMA_SQL)
        rows = [
            ("A", {"to": "COMPLETED", "children": [{"id": "T", "status": "COMPLETED"}]}),
            ("B", {"to": "COMPLETED"}),
        ]
        conn.executemany(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES ('2026-01-01 00:00:00', 'a', 'rollup', ?, ?, ?)",
            [(target, json.dumps(payload), json.dumps(payload)) for target, payload in rows],
        )

        schema.merge_words_in_ledger(conn, "ledger_events WHERE target_id = 'A'")

        stored = conn.execute(
            "SELECT target_id, payload_json, diff_json FROM ledger_events ORDER BY target_id"
        ).fetchall()
    done = {"to": "DONE", "children": [{"id": "T", "status": "DONE"}]}
    assert [(t, json.loads(p), json.loads(d)) for t, p, d in stored] == [
        ("A", done, done),
        ("B", {"to": "COMPLETED"}, {"to": "COMPLETED"}),
    ]
