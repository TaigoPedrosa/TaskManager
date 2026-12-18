import importlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support.closing import closed_with_test
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import stores
from taskmanager.engine.archive import (
    ARCHIVE_FILE,
    archive_blockers,
    archive_due,
    archive_path,
    archive_schedule,
    completion_times,
)
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.operations.decisions import DecisionWrites
from taskmanager.engine.stores import Store

STEP = "0005_merge_words"
runner = CliRunner()

SPEC_MERGE = (
    "2026-11-30 10:00 .: merged on main\nsquash: . abc1234\nsquash: web def5678\n"
    "2026-11-30 11:00 .: merged on main\nsquash: . fedcba9"
)
# The latest squash commit per repository.
SQUASHES = "squash commits are . fedcba9, web def5678"
# Each node whose review or fix is owed, and the status it held.
OWED = {
    "SPEC-LANDED": "LANDED",
    "TASK-REVIEWING": "REVIEWING",
    "TASK-INVESTIGATING": "INVESTIGATING",
    "TASK-FAILED": "FAILED",
    "PLAN-REVIEWED": "REVIEWED",
    "PLAN-FIXING": "FIXING",
    "PLAN-FIXED": "FIXED",
}
NOT_OWED = {
    "TASK-REVIEWED": "REVIEWED",
    "PLAN-OFF-TARGET": "REVIEWED",
    "TASK-IMPLEMENTING": "IMPLEMENTING",
}
LEASED = ("TASK-REVIEWING", "TASK-INVESTIGATING", "PLAN-FIXING", "TASK-IMPLEMENTING")


def invoke(*args: str) -> tuple[int, str]:
    done = runner.invoke(app, list(args))
    return done.exit_code, " ".join(done.output.split())


def _node(conn: sqlite3.Connection, node_id: str, kind: str, status: str, **columns: Any) -> None:
    names = ["id", "kind", "title", "status", *columns]
    conn.execute(
        f"INSERT INTO nodes ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
        (node_id, kind, node_id, status, *columns.values()),
    )
    conn.execute(
        "INSERT INTO nodes_fts (rowid, node_id, title, frontmatter_text, content_text) "
        "SELECT rowid, id, title, frontmatter_json, '' FROM nodes WHERE id = ?",
        (node_id,),
    )


def _lease(conn: sqlite3.Connection, node_id: str, action: str) -> None:
    now = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO leases (task_id, agent_id, session_id, worktree_path, branch_name, "
        "acquired_at, last_heartbeat, ttl_seconds, action, model, token) "
        "VALUES (?, 'agent', 's', ?, ?, ?, ?, 3600, ?, 'standard', 'tok')",
        (node_id, f"/wt/{node_id}", f"tm/{node_id}", now, now, action),
    )
    conn.execute(
        "INSERT INTO file_locks (domain, file_path, scope, task_id, lock_type) "
        "VALUES ('main', ?, '', ?, 'exclusive')",
        (f"src/{node_id}.py", node_id),
    )


def stored_before_the_step(db_file: Path, *, leases: bool = True) -> None:
    """`db_file` taken back to the schema before the step, holding one node of each owed shape
    and three that owe nothing, one of those with a live lease."""
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        _node(conn, "SPEC-LANDED", "spec", "LANDED", on_target=1)
        conn.execute(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES ('SPEC-LANDED', 'merge', 1, '## Merge', ?)",
            (SPEC_MERGE,),
        )
        conn.execute(
            "UPDATE nodes_fts SET content_text = ? WHERE node_id = 'SPEC-LANDED'", (SPEC_MERGE,)
        )
        _node(conn, "TASK-REVIEWING", "task", "REVIEWING", claimed_from="LANDED", on_target=1)
        _node(
            conn,
            "TASK-INVESTIGATING",
            "task",
            "INVESTIGATING",
            claimed_from="FAILED",
            resume_at="LANDED",
        )
        _node(conn, "TASK-FAILED", "task", "FAILED", resume_at="LANDED")
        _node(conn, "PLAN-REVIEWED", "plan", "REVIEWED", outcome="reject", on_target=1)
        _node(conn, "PLAN-FIXING", "plan", "FIXING", claimed_from="REVIEWED", on_target=1)
        _node(conn, "PLAN-FIXED", "plan", "FIXED", fix_for="reject", on_target=1)
        _node(conn, "TASK-REVIEWED", "task", "REVIEWED", outcome="approve", on_target=1)
        _node(conn, "PLAN-OFF-TARGET", "plan", "REVIEWED", outcome="approve")
        _node(conn, "TASK-IMPLEMENTING", "task", "IMPLEMENTING", claimed_from="READY")
        if leases:
            _lease(conn, "TASK-REVIEWING", "review")
            _lease(conn, "TASK-INVESTIGATING", "investigate")
            _lease(conn, "PLAN-FIXING", "fix")
            _lease(conn, "TASK-IMPLEMENTING", "implement")
        conn.commit()


def rows(db_file: Path, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db_file)) as conn:
        return conn.execute(sql).fetchall()


def merge_of(db_file: Path, node_id: str) -> str | None:
    held = rows(
        db_file,
        f"SELECT content FROM node_sections WHERE node_id = '{node_id}' AND section_key = 'merge'",
    )
    return held[0][0] if held else None


def decisions(root: Path) -> dict[str, Any]:
    repo = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    return {d.id: d for d in repo.list_nodes(kind=NodeKind.DECISION)}


def test_the_step_moves_each_owed_node_to_done_and_tm_db_migrate_raises_one_decision_each(
    estate: Path,
) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    stored_before_the_step(db_file)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    statuses = dict(rows(db_file, "SELECT id, status FROM nodes WHERE kind <> 'decision'"))
    assert {n: statuses[n] for n in OWED} == dict.fromkeys(OWED, "DONE")
    assert {n: statuses[n] for n in NOT_OWED} == NOT_OWED
    stepless = rows(
        db_file,
        "SELECT id FROM nodes WHERE status = 'DONE' AND claimed_from IS NULL "
        "AND resume_at IS NULL AND on_target = 1",
    )
    assert {n for (n,) in stepless} == set(OWED)
    assert rows(db_file, "SELECT task_id FROM leases") == [("TASK-IMPLEMENTING",)]
    assert rows(db_file, "SELECT task_id FROM file_locks") == [("TASK-IMPLEMENTING",)]
    for node_id, was in OWED.items():
        line = f"owed: review (migrated from {was})"
        before = f"{SPEC_MERGE}\n\n" if node_id == "SPEC-LANDED" else ""
        assert merge_of(db_file, node_id) == before + line
    for node_id in NOT_OWED:
        assert merge_of(db_file, node_id) is None
    searched = rows(db_file, "SELECT node_id FROM nodes_fts WHERE content_text MATCH 'owed'")
    assert {n for (n,) in searched} == set(OWED)

    raised = decisions(estate)
    assert set(raised) == {f"decision-owed-review-{n}" for n in OWED}
    repo = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))
    for node_id, was in OWED.items():
        decision_id = f"decision-owed-review-{node_id}"
        assert f"Raised {decision_id}" in output
        data = read_decision(raised[decision_id])
        assert data.raised_by == "tm-db-migrate"
        assert data.subject == node_id
        assert [(o.key, o.label, o.description, o.effect.value) for o in data.options] == [
            ("accept", "Accept as merged", "nothing changes", "none"),
            (
                "review",
                "Review it",
                (
                    f"tm task reopen {node_id}, then tm task add a review task whose "
                    "verification reads those commits"
                ),
                "none",
            ),
        ]
        assert repo.get_blocked_by(decision_id) == []
        assert repo.landing_blocked(decision_id) == []
        question = raised[decision_id].title
        assert node_id in question
        assert f"review still owed (migrated from {was})" in question
    spec_question = raised["decision-owed-review-SPEC-LANDED"].title
    assert SQUASHES in spec_question
    assert "no squash commit" in raised["decision-owed-review-PLAN-FIXED"].title
    assert [n.id for n in repo.list_nodes() if n.id in OWED] == sorted(OWED)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    assert "Raised" not in output
    assert set(decisions(estate)) == set(raised)


def test_a_run_stopped_inside_the_decision_loop_leaves_the_rerun_raising_only_the_rest(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored_before_the_step(estate / ".taskmanager" / "state.db", leases=False)
    add = DecisionWrites.add_decision
    calls: list[str] = []

    def dies_on_the_third(self: DecisionWrites, *args: Any, **kwargs: Any) -> str:
        if len(calls) == 2:
            raise RuntimeError("killed between decisions")
        calls.append(add(self, *args, **kwargs))
        return calls[-1]

    monkeypatch.setattr(DecisionWrites, "add_decision", dies_on_the_third)
    stopped = runner.invoke(app, ["db", "migrate", "-C", str(estate)])
    assert isinstance(stopped.exception, RuntimeError)
    assert set(decisions(estate)) == set(calls)
    monkeypatch.setattr(DecisionWrites, "add_decision", add)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    rest = {f"decision-owed-review-{n}" for n in OWED} - set(calls)
    assert {d for d in rest if f"Raised {d}" in output} == rest
    assert not [d for d in calls if f"Raised {d}" in output]
    assert set(decisions(estate)) == {f"decision-owed-review-{n}" for n in OWED}


def test_archive_db_takes_the_same_rewrite_and_raises_no_decision(estate: Path) -> None:
    stores.ensure(estate, Store.archive)
    stored_before_the_step(archive_path(estate), leases=False)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    statuses = dict(rows(archive_path(estate), "SELECT id, status FROM nodes"))
    assert {n: statuses[n] for n in OWED} == dict.fromkeys(OWED, "DONE")
    assert merge_of(archive_path(estate), "PLAN-FIXED") == "owed: review (migrated from FIXED)"
    assert decisions(estate) == {}
    moved = rows(
        archive_path(estate),
        "SELECT target_id FROM ledger_events WHERE command = 'db migrate' ORDER BY target_id",
    )
    assert [n for (n,) in moved] == sorted(OWED)
    assert "Raised" not in output


def write_export(directory: Path) -> None:
    """An export at the format before the merge words, holding a merged spec whose review is
    owed, with a plan on its target that its review approved with minor findings left to fix, and
    a task that owes nothing."""
    directory.mkdir()
    (directory / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    plan = {
        "id": "OLD-P",
        "kind": "plan",
        "title": "OLD-P",
        "status": "REVIEWED",
        "outcome": "approve",
        "on_target": True,
        "tasks": [
            {"id": "OLD-P-t", "kind": "task", "title": "t", "status": "COMPLETED"},
            {
                "id": "OLD-P-r",
                "kind": "task",
                "title": "r",
                "status": "REVIEWING",
                "claimed_from": "LANDED",
                "on_target": True,
            },
        ],
    }
    spec = {
        "id": "OLD",
        "kind": "spec",
        "title": "OLD",
        "status": "LANDED",
        "on_target": True,
        "sections": [
            {"key": "context", "ordinal": 1, "header": "## Context", "content": "why"},
            {"key": "merge", "ordinal": 2, "header": "## Merge", "content": SPEC_MERGE},
        ],
    }
    (directory / "_spec-OLD.json").write_text(json.dumps({"spec": spec, "plans": [plan]}))


def test_a_restored_export_of_the_format_before_maps_an_owed_node_with_its_decision(
    tmp_path: Path,
) -> None:
    write_export(tmp_path / "old")
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(tmp_path / "old"), "-C", str(fresh))

    assert code == 0, output
    db_file = fresh / ".taskmanager" / "state.db"
    statuses = dict(
        rows(
            db_file,
            "SELECT id, status FROM nodes WHERE kind <> 'decision' AND claimed_from IS NULL",
        )
    )
    assert statuses == {"OLD": "DONE", "OLD-P": "DONE", "OLD-P-t": "DONE", "OLD-P-r": "DONE"}
    assert merge_of(db_file, "OLD-P-r") == "owed: review (migrated from REVIEWING)"
    assert merge_of(db_file, "OLD") == f"{SPEC_MERGE}\n\nowed: review (migrated from LANDED)"
    assert merge_of(db_file, "OLD-P") == "owed: fix (migrated from REVIEWED)"
    assert merge_of(db_file, "OLD-P-t") is None
    raised = decisions(fresh)
    assert set(raised) == {
        "decision-owed-review-OLD",
        "decision-owed-review-OLD-P",
        "decision-owed-review-OLD-P-r",
    }
    assert SQUASHES in raised["decision-owed-review-OLD"].title
    assert "minor findings still owed" in raised["decision-owed-review-OLD-P"].title
    assert "raised decision-owed-review-OLD:" in output


def test_a_restored_older_archive_takes_the_rewrite_and_raises_no_decision(
    tmp_path: Path, estate: Path
) -> None:
    stores.ensure(estate, Store.archive)
    stored_before_the_step(archive_path(estate), leases=False)
    old = tmp_path / "old"
    old.mkdir()
    (old / "_format.json").write_text(json.dumps({"format": "tm-lifecycle", "version": 8}))
    shutil.copyfile(archive_path(estate), old / ARCHIVE_FILE)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    code, output = invoke("restore", str(old), "-C", str(fresh))

    assert code == 0, output
    statuses = dict(rows(archive_path(fresh), "SELECT id, status FROM nodes"))
    assert {n: statuses[n] for n in OWED} == dict.fromkeys(OWED, "DONE")
    assert {n: statuses[n] for n in NOT_OWED} == NOT_OWED
    assert merge_of(archive_path(fresh), "SPEC-LANDED") == (
        f"{SPEC_MERGE}\n\nowed: review (migrated from LANDED)"
    )
    assert decisions(fresh) == {}
    moved = rows(
        archive_path(fresh),
        "SELECT target_id FROM ledger_events WHERE command = 'db migrate' ORDER BY target_id",
    )
    assert [n for (n,) in moved] == sorted(OWED)


def test_a_migrated_owed_container_is_not_archived_while_its_decision_is_open(
    estate: Path,
) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    stored_before_the_step(db_file, leases=False)
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute("UPDATE nodes SET updated_at = '2000-01-01 00:00:00' WHERE id = 'SPEC-LANDED'")
        conn.commit()
    before = datetime.now(tz=UTC).replace(microsecond=0)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    ledger = LedgerRepository(db)
    moves = [e.payload for e in ledger.list_events("SPEC-LANDED") if e.command == "db migrate"]
    assert moves == [{"from": "LANDED", "to": "DONE", "owed": "review"}]
    spec = NodeRepository(db).get_node("SPEC-LANDED")
    assert spec is not None
    assert spec.updated_at >= before
    assert completion_times([spec], ledger)["SPEC-LANDED"] >= before
    assert archive_schedule([spec], ledger, before + timedelta(hours=1), 72).due == []
    much_later = before + timedelta(days=365)
    assert archive_due(estate, much_later) == []
    assert (
        "decision decision-owed-review-SPEC-LANDED is open about SPEC-LANDED"
        in archive_blockers(estate, "SPEC-LANDED")
    )

    code, output = invoke(
        "decision",
        "answer",
        "decision-owed-review-SPEC-LANDED",
        "--option",
        "accept",
        "-C",
        str(estate),
    )

    assert code == 0, output
    assert archive_due(estate, much_later) == ["SPEC-LANDED"]


def _before_the_step(db_file: Path, *nodes: tuple[str, str, str, dict[str, Any]]) -> None:
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, STEP)
        for node_id, kind, status, columns in nodes:
            _node(conn, node_id, kind, status, **columns)
        conn.commit()


# Each container on its target at a step of its post-merge review or fix, and what it stands at.
OWING_CONTAINERS = {
    "C-REVIEWING-FIXED": ("REVIEWING", {"claimed_from": "FIXED", "fix_for": "reject"}),
    "C-MERGING-FIXED": ("MERGING", {"claimed_from": "FIXED", "fix_for": "reject"}),
    "C-MERGING-REVIEWED": ("MERGING", {"claimed_from": "REVIEWED", "outcome": "reject"}),
    "C-FAILED-REVIEWED": ("FAILED", {"resume_at": "REVIEWED", "outcome": "reject"}),
    "C-FAILED-FIXED": ("FAILED", {"resume_at": "FIXED", "fix_for": "reject"}),
    "C-INVESTIGATING-REVIEWED": (
        "INVESTIGATING",
        {"claimed_from": "FAILED", "resume_at": "REVIEWED", "outcome": "reject"},
    ),
    "C-INVESTIGATING-FIXED": (
        "INVESTIGATING",
        {"claimed_from": "FAILED", "resume_at": "FIXED", "fix_for": "reject"},
    ),
}


def test_every_container_owing_a_post_merge_step_migrates_alike(estate: Path) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    _before_the_step(
        db_file,
        *(
            (node_id, "plan", status, {**columns, "on_target": 1})
            for node_id, (status, columns) in OWING_CONTAINERS.items()
        ),
        ("C-FAILED-ONLY", "plan", "FAILED", {"outcome": "reject", "on_target": 1}),
        (
            "C-OFF-TARGET",
            "plan",
            "MERGING",
            {"claimed_from": "FIXED", "fix_for": "reject", "review_cycles": 1},
        ),
        ("T-MERGING", "task", "MERGING", {"claimed_from": "FIXED", "on_target": 1}),
    )
    with closing(sqlite3.connect(db_file)) as conn:
        for node_id in ("C-REVIEWING-FIXED", "C-MERGING-FIXED", "C-INVESTIGATING-FIXED"):
            _lease(conn, node_id, "review")
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat) "
            "VALUES ('j1', 'land', 'C-MERGING-FIXED', '.', 'main', 'needs_agent', 'gate', "
            "'2026-01-01 00:00:00')"
        )
        conn.commit()

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    statuses = dict(rows(db_file, "SELECT id, status FROM nodes WHERE kind <> 'decision'"))
    assert {n: statuses[n] for n in OWING_CONTAINERS} == dict.fromkeys(OWING_CONTAINERS, "DONE")
    assert {n: statuses[n] for n in ("C-FAILED-ONLY", "C-OFF-TARGET", "T-MERGING")} == {
        "C-FAILED-ONLY": "FAILED",
        "C-OFF-TARGET": "MERGING",
        "T-MERGING": "MERGING",
    }
    assert rows(db_file, "SELECT task_id FROM leases") == []
    assert rows(db_file, "SELECT id, state FROM jobs") == [("j1", "expired")]
    for node_id, (status, _) in OWING_CONTAINERS.items():
        assert merge_of(db_file, node_id) == f"owed: review (migrated from {status})"
        assert f"Raised decision-owed-review-{node_id}" in output
    assert set(decisions(estate)) == {f"decision-owed-review-{n}" for n in OWING_CONTAINERS}


def test_an_approved_container_owes_its_minor_fix_not_a_review(estate: Path) -> None:
    db_file = estate / ".taskmanager" / "state.db"
    approved = {
        "A-REVIEWED": ("REVIEWED", {"outcome": "approve"}),
        "A-FIXING": ("FIXING", {"claimed_from": "REVIEWED", "fix_for": "approve"}),
        "A-FIXED": ("FIXED", {"fix_for": "approve"}),
        "A-MERGING": ("MERGING", {"claimed_from": "FIXED", "fix_for": "approve"}),
    }
    _before_the_step(
        db_file,
        *(
            (node_id, "spec", status, {**columns, "outcome": "approve", "on_target": 1})
            for node_id, (status, columns) in approved.items()
        ),
        ("R-FIXED", "spec", "FIXED", {"fix_for": "reject", "outcome": "reject", "on_target": 1}),
    )

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    assert merge_of(db_file, "R-FIXED") == "owed: review (migrated from FIXED)"
    raised = decisions(estate)
    for node_id, (status, _) in approved.items():
        assert merge_of(db_file, node_id) == f"owed: fix (migrated from {status})"
        decision = raised[f"decision-owed-review-{node_id}"]
        assert decision.title == (
            f"{node_id} is merged with the fix of its minor findings still owed (migrated from "
            f"{status}); its :merge records no squash commit. Accept it as merged, or fix them?"
        )
        assert [(o.key, o.label, o.description) for o in read_decision(decision).options] == [
            ("accept", "Accept as merged", "nothing changes"),
            (
                "fix",
                "Fix them",
                (
                    f"tm task reopen {node_id}, then tm task add a fix task for its open minor "
                    "findings"
                ),
            ),
        ]
    assert "its review still owed" in raised["decision-owed-review-R-FIXED"].title


def test_a_migration_stopped_after_its_ledger_write_records_each_move_once(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored_before_the_step(estate / ".taskmanager" / "state.db", leases=False)
    step = importlib.import_module(f"taskmanager.db.state_steps.{STEP}")
    rewrite_jobs = step._rewrite_jobs

    def dies(conn: sqlite3.Connection) -> None:
        raise RuntimeError("killed before the step commits")

    monkeypatch.setattr(step, "_rewrite_jobs", dies)
    stopped = runner.invoke(app, ["db", "migrate", "-C", str(estate)])
    assert isinstance(stopped.exception, RuntimeError)
    monkeypatch.setattr(step, "_rewrite_jobs", rewrite_jobs)

    code, output = invoke("db", "migrate", "-C", str(estate))

    assert code == 0, output
    moved = rows(
        estate / ".taskmanager" / "audit.db",
        "SELECT target_id FROM ledger_events WHERE command = 'db migrate' ORDER BY target_id",
    )
    assert [n for (n,) in moved] == sorted(OWED)
