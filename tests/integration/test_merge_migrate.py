"""One `tm db migrate` takes an estate holding every shape a tm that said "land" could store to the
merge words, and tm, the web body and a merge job run on the result."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from support.owned import proved, tok
from support.schemas import migrated_through_every_step, without_step

from integration.flow_estate import copied, quick_tm  # noqa: F401
from integration.merge_fixture import (
    DONE,
    LAND_ON_IN_A_VALUE,
    LAND_STEPS,
    OWED,
    RUN,
    SPEC_MERGE,
    SQUASHES,
    STEP,
    UNITS,
    build,
    state_db,
    stored_lease,
    stored_node,
)
from integration.test_investigate_upgrade import downgrade_to_schema_10, ok, rows, tm
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import stores
from taskmanager.engine.archive import archive_path
from taskmanager.engine.claims import Claims
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.stores import Store
from taskmanager.web.app import create_app

# The estate helpers sit beside the unit tests, with no __init__.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import attach_landing, commit, declare, stored, unsynced  # noqa: F401

pytestmark = pytest.mark.usefixtures("unsynced")


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    return copied("merge-migrate", build, tmp_path / "estate", prove=False)


@pytest.fixture
def migrated(estate: Path) -> tuple[Path, str]:
    return estate, ok(estate, "db", "migrate").stdout


def decisions(root: Path) -> dict[str, Any]:
    repo = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    return {d.id: d for d in repo.list_nodes(kind=NodeKind.DECISION)}


def merge_section(db_file: Path, node_id: str) -> str:
    (content,) = rows(
        db_file,
        f"SELECT content FROM node_sections WHERE node_id = '{node_id}' AND section_key = 'merge'",
    )[0]
    return str(content)


def test_the_estate_is_stored_in_the_land_words_before_the_migration(estate: Path) -> None:
    db_file = state_db(estate)

    assert not migrated_through_every_step(db_file)
    statuses = dict(rows(db_file, "SELECT id, status FROM nodes WHERE kind <> 'decision'"))
    assert statuses[DONE] == "COMPLETED"
    assert statuses["OLD-SPEC"] == "LANDED"
    assert {r[0] for r in rows(db_file, "SELECT kind FROM jobs")} == {"land", "sync"}
    assert rows(db_file, "SELECT stage FROM node_conditions") == [("landing",)]
    assert "after_land" in (estate / ".taskmanager" / "config.yaml").read_text()


def test_the_migration_rewrites_each_stored_value_and_a_second_one_changes_nothing(
    migrated: tuple[Path, str], estate: Path
) -> None:
    root, output = migrated
    db_file = state_db(root)

    assert migrated_through_every_step(db_file)
    statuses = dict(rows(db_file, "SELECT id, status FROM nodes WHERE kind <> 'decision'"))
    assert statuses[DONE] == "DONE"
    assert {n: statuses[n] for n in OWED} == dict.fromkeys(OWED, "DONE")
    assert statuses[RUN] == "READY"
    assert rows(db_file, "SELECT COUNT(*) FROM nodes WHERE status IN ('LANDED', 'COMPLETED')") == [
        (0,)
    ]
    assert rows(db_file, "SELECT COUNT(*) FROM nodes WHERE claimed_from = 'LANDED'") == [(0,)]
    assert rows(db_file, "SELECT COUNT(*) FROM nodes WHERE resume_at = 'LANDED'") == [(0,)]
    assert rows(db_file, "SELECT task_id FROM leases") == []
    assert rows(db_file, "SELECT task_id FROM file_locks") == []

    assert rows(db_file, "SELECT merge_order FROM nodes WHERE id = 'OLD-SPEC'") == [
        (json.dumps(["web", "core"]),)
    ]
    (frontmatter,) = rows(db_file, "SELECT frontmatter_json FROM nodes WHERE id = 'OLD-SPEC'")[0]
    assert json.loads(frontmatter) == {"merge_on": "release", "note": "kept"}
    (plan_frontmatter,) = rows(db_file, "SELECT frontmatter_json FROM nodes WHERE id = 'OLD-PLAN'")[
        0
    ]
    assert json.loads(plan_frontmatter) == LAND_ON_IN_A_VALUE

    jobs = {
        job_id: (kind, step)
        for job_id, kind, step in rows(db_file, "SELECT id, kind, step FROM jobs")
    }
    assert jobs == {
        "land-start": ("merge", "merge-ref"),
        "land-gate": ("merge", "checks"),
        "land-push": ("merge", "merge"),
        "land-verify": ("merge", "merge"),
        "sync-parked": ("sync", "gate"),
    }
    assert set(LAND_STEPS) <= set(jobs)
    (raw,) = rows(db_file, "SELECT phases_json FROM jobs WHERE id = 'land-push'")[0]
    phases = json.loads(raw)
    assert [p["step"] for p in phases] == ["merge-ref", "merge"]
    assert [q["name"] for q in phases[1]["parts"]] == ["after_merge", "push"]
    (result,) = rows(db_file, "SELECT result_json FROM jobs WHERE id = 'sync-parked'")[0]
    assert json.loads(result)["units"] == [[*unit, True] for unit in UNITS]

    assert rows(db_file, "SELECT stage FROM node_conditions") == [("merge",)]
    assert rows(db_file, "SELECT source FROM node_findings") == [("merge",)]

    ledger = rows(
        estate / ".taskmanager" / "audit.db",
        f"SELECT command, payload_json, diff_json FROM ledger_events WHERE target_id = '{DONE}' "
        "AND actor_id = 'agent' ORDER BY id",
    )
    assert [c for c, _, _ in ledger] == ["task complete", "job merge", "job merge"]
    assert json.loads(ledger[0][1]) == {"status": "DONE"}
    assert json.loads(ledger[0][2]) == {"status": ["IMPLEMENTED", "DONE"]}
    assert json.loads(ledger[1][1])["event"] == "merged"
    assert json.loads(ledger[2][1])["event"] == "parked"

    document = yaml.safe_load((root / ".taskmanager" / "config.yaml").read_text())
    assert document["repos"]["core"]["after_merge"] == "true"
    assert "after_land" not in document["repos"]["core"]
    assert (root / ".taskmanager" / "config.yaml.bak").exists()

    for node_id, was in OWED.items():
        before = f"{SPEC_MERGE}\n\n" if node_id == "OLD-SPEC" else ""
        assert merge_section(db_file, node_id) == f"{before}owed: review (migrated from {was})"
    assert rows(db_file, "SELECT COUNT(*) FROM node_sections WHERE section_key = 'merge'") == [
        (len(OWED),)
    ]

    raised = decisions(root)
    assert set(raised) == {f"decision-owed-review-{n}" for n in OWED}
    for node_id in OWED:
        assert f"Raised decision-owed-review-{node_id}" in " ".join(output.split())
        data = read_decision(raised[f"decision-owed-review-{node_id}"])
        assert data.subject == node_id
    assert SQUASHES in raised["decision-owed-review-OLD-SPEC"].title

    again = ok(root, "db", "migrate")
    assert "nothing to migrate" in again.stdout
    assert "Raised" not in again.stdout
    assert set(decisions(root)) == set(raised)


def test_tm_lists_the_migrated_nodes_and_its_web_body_reads_the_merge_words(
    migrated: tuple[Path, str],
) -> None:
    root, _ = migrated

    listed = json.loads(ok(root, "task", "list", "--json").stdout)
    assert {n["id"]: n["status"] for n in listed}[DONE] == "DONE"
    assert {n["id"]: n["status"] for n in listed}["OLD-CLAIMED"] == "DONE"

    with TestClient(create_app(root)) as client:
        body = client.get(f"/api/nodes/{DONE}").json()
        owed = client.get("/api/nodes/OLD-SPEC").json()

    assert body["node"]["status"] == "DONE"
    assert {j["id"]: (j["kind"], j["step"]) for j in body["jobs"]}["land-gate"] == (
        "merge",
        "checks",
    )
    assert [p["step"] for j in body["jobs"] if j["id"] == "land-push" for p in j["phases"]] == [
        "merge-ref",
        "merge",
    ]
    assert owed["node"]["status"] == "DONE"
    assert owed["node"]["frontmatter"]["merge_on"] == "release"


def test_a_stored_landing_finding_migrates_to_a_merge_finding(estate: Path) -> None:
    with closing(sqlite3.connect(state_db(estate))) as conn:
        conn.execute(
            "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
            "VALUES (?, 2, 'landing', 'blocking', 'landing', 'red at the tip'), "
            "(?, 3, 'review', 'minor', 'landing', 'names the old word')",
            (DONE, DONE),
        )
        conn.commit()

    ok(estate, "db", "migrate")

    listed = json.loads(ok(estate, "finding", "list", DONE, "--json").stdout)
    assert [(f["number"], f["source"], f["at"]) for f in listed] == [
        (1, "merge", "a.py"),
        (2, "merge", "merge"),
        (3, "review", "landing"),
    ]


def mid_merge(estate: Path, claimed_from: str, merge: str | None = None, **columns: Any) -> None:
    """Spec MID, sent to its merge from `claimed_from` before any review, its land job waiting
    for an agent, with `merge` as its :merge when given."""
    with closing(sqlite3.connect(state_db(estate))) as conn:
        stored_node(conn, "MID", "spec", "MERGING", claimed_from=claimed_from, **columns)
        stored_lease(conn, "MID", "merge")
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat) "
            "VALUES ('land-mid', 'land', 'MID', 'core', 'main', 'needs_agent', 'start', "
            "'2026-12-01 10:00:00')"
        )
        if merge is not None:
            conn.execute(
                "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
                "VALUES ('MID', 'merge', 1, '## Merge', ?)",
                (merge,),
            )
        conn.commit()


@pytest.mark.parametrize(
    ("claimed_from", "columns"),
    [
        ("IMPLEMENTED", {}),
        ("FIXED", {"outcome": "merge_failed", "fix_for": "merge_failed"}),
        ("REVIEWED", {"outcome": "merge_failed"}),
    ],
)
def test_a_container_whose_merge_job_waits_for_an_agent_at_migrate_still_owes_its_one_review(
    estate: Path, claimed_from: str, columns: dict[str, str]
) -> None:
    mid_merge(estate, claimed_from, **columns)

    output = ok(estate, "db", "migrate").stdout

    got = json.loads(ok(estate, "task", "get", "MID", "--json").stdout)
    assert (got["status"], got["next_action"], got["lease"]) == (claimed_from, "review", None)
    db_file = state_db(estate)
    assert rows(db_file, "SELECT kind, state FROM jobs WHERE id = 'land-mid'") == [
        ("merge", "expired")
    ]
    assert rows(db_file, "SELECT 1 FROM file_locks WHERE task_id = 'MID'") == []
    assert "decision-owed-review-MID" not in decisions(estate)
    assert "decision-owed-review-MID" not in output
    moves = rows(
        db_file.with_name("audit.db"),
        "SELECT payload_json FROM ledger_events WHERE command = 'db migrate' AND target_id = 'MID'",
    )
    assert [json.loads(m[0]) for m in moves] == [
        {"from": "MERGING", "to": claimed_from, "owed": "review"}
    ]


def test_a_container_whose_merge_moved_one_repository_at_migrate_owes_that_codes_review(
    estate: Path,
) -> None:
    mid_merge(estate, "IMPLEMENTED", "2026-12-01 10:00 web: merged on main\nsquash: web def5678")

    output = ok(estate, "db", "migrate").stdout

    got = json.loads(ok(estate, "task", "get", "MID", "--json").stdout)
    assert (got["status"], got["next_action"]) == ("IMPLEMENTED", "review")
    assert merge_section(state_db(estate), "MID").endswith(
        "\n\nowed: review (migrated from MERGING)"
    )
    assert "Raised decision-owed-review-MID" in output
    assert (
        "its squash commits are web def5678" in decisions(estate)["decision-owed-review-MID"].title
    )


def test_a_reviewed_container_whose_merge_job_waits_at_migrate_keeps_its_merge(
    estate: Path,
) -> None:
    mid_merge(estate, "FIXED", fix_for="reject", outcome="reject", review_cycles=1)

    ok(estate, "db", "migrate")

    got = json.loads(ok(estate, "task", "get", "MID", "--json").stdout)
    assert got["status"] == "MERGING"
    assert rows(state_db(estate), "SELECT state FROM jobs WHERE id = 'land-mid'") == [
        ("needs_agent",)
    ]


def test_a_merge_job_runs_on_the_migrated_estate(migrated: tuple[Path, str]) -> None:
    root, _ = migrated
    claims = closed_with_test(Claims.open(root))
    landing = attach_landing(claims)

    implementer = claims.start(RUN, "implementer", "s1")
    assert implementer.action == Action.IMPLEMENT, implementer
    assert implementer.worktree is not None
    commit(Path(implementer.worktree), "run.py", "x = 1\n", f"{RUN}: run.py")
    declare(claims, RUN, "run.py")
    proved(claims, RUN)
    assert claims.complete(RUN, token=tok(claims, RUN)) == Status.IMPLEMENTED
    merge = claims.start(RUN, "merger", "s1")

    assert merge.action == Action.MERGE, merge
    assert merge.job is not None
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert stored(claims, RUN).status == Status.DONE
    job = claims.jobs.get(merge.job)
    assert job is not None and job.kind == "merge"
    assert [p.step for p in job.phases][-3:] == ["merge-ref", "checks", "merge"]


def test_a_schema_10_estate_migrates_through_to_the_new_version_and_tm_boots_on_it(
    estate: Path,
) -> None:
    db_file = state_db(estate)
    downgrade_to_schema_10(db_file)
    with closing(sqlite3.connect(db_file)) as conn:
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, on_target) "
            "VALUES ('OLD-DONE-10', 'task', 'old', 'COMPLETED', 1)"
        )
        conn.commit()
    assert rows(db_file, "PRAGMA user_version") == [(10,)]

    ok(estate, "db", "migrate")

    assert migrated_through_every_step(db_file)
    statuses = {
        n["id"]: n["status"] for n in json.loads(ok(estate, "task", "list", "--json").stdout)
    }
    assert statuses["OLD-DONE-10"] == "DONE"
    # Schema 10 has no `resume_at`, so a node resuming at LANDED never carried the debt.
    assert set(decisions(estate)) == {
        f"decision-owed-review-{n}" for n in OWED if n != "OLD-RESUME"
    }
    assert tm(estate, "db", "migrate").exit_code == 0


def test_an_archive_holding_a_completed_node_migrates_with_no_decision(estate: Path) -> None:
    stores.ensure(estate, Store.archive)
    archive = archive_path(estate)
    with closing(sqlite3.connect(archive)) as conn:
        without_step(conn, STEP)
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, on_target) "
            "VALUES ('ARCHIVED', 'task', 'archived', 'COMPLETED', 1)"
        )
        conn.commit()

    output = ok(estate, "db", "migrate").stdout

    assert rows(archive, "SELECT status FROM nodes WHERE id = 'ARCHIVED'") == [("DONE",)]
    assert not [d for d in decisions(estate) if "ARCHIVED" in d]
    assert "decision-owed-review-ARCHIVED" not in output
