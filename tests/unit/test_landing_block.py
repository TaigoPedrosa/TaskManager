"""A decision can hold a node's landing alone, and a block raised while a node is in a step is
stored and holds the step after it."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from lifecycle_estate import add, gated, make_estate, proved, stored, unsynced, worked  # noqa: F401
from support.schemas import (
    before_schema_18,
    before_schema_19,
    before_schema_20,
    before_schema_21,
    before_schema_24,
    before_schema_25,
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Condition, Job, Lease, NodeRelation
from taskmanager.core.status import (
    Action,
    ConditionStage,
    DecisionEffect,
    DecisionStatus,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Status,
)
from taskmanager.db.schema import STATE_SCHEMA_SQL, STATE_SCHEMA_VERSION
from taskmanager.engine import selection
from taskmanager.engine.archive import archive_path, archive_spec, unarchive_spec
from taskmanager.engine.claims import Claims
from taskmanager.engine.decisions import open_failed_decision
from taskmanager.engine.discovery import discover
from taskmanager.engine.operations import OperationError
from taskmanager.engine.selection.candidates import OWNERS_FAILED
from taskmanager.web.app import create_app

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def estate(tmp_path: Path) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path, config=gated("api"))
    return claims, tmp_path / "estate"


def raise_decision(root: Path, slug: str, *blocks: str) -> str:
    ok(root, "decision", "add", f"{slug}?", "--slug", slug, *blocks)
    return f"decision-{slug}"


def offered(claims: Claims) -> tuple[dict[str, Action], list[str]]:
    found, held = selection.candidates(
        claims.snapshots.build(),
        None,
        models=claims.config.models,
        next_step=claims.next_step,
        blocked_reason=claims.blocked_reason,
    )
    return {c.node.id: c.action for c in found}, held


def got(root: Path, node_id: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", node_id, "--json").stdout)
    return doc


def stage_of(root: Path, node_id: str, dep: str) -> str:
    return next(d["stage"] for d in got(root, node_id)["depends_on"] if d["id"] == dep)


def answer(root: Path, decision: str) -> None:
    ok(root, "decision", "answer", decision, "--custom", "go ahead")


def merge_next(claims: Claims, node_id: str, **columns: object) -> None:
    add(
        claims,
        node_id,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
        **columns,
    )


def test_a_landing_block_holds_only_the_merge_step_until_it_is_answered(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    merge_next(claims, "T-MERGE")
    add(claims, "T-IMPL")
    add(claims, "T-REV", status=Status.IMPLEMENTED)
    add(claims, "T-FIX", status=Status.REVIEWED, outcome=Outcome.REJECT, review_cycles=1)
    held = raise_decision(root, "release", "--blocks-landing", "T-MERGE,T-IMPL,T-REV,T-FIX")

    found, waiting = offered(claims)

    assert found == {"T-IMPL": Action.IMPLEMENT, "T-REV": Action.REVIEW, "T-FIX": Action.FIX}
    assert f"T-MERGE: awaiting decision {held}" in waiting
    blocked = claims.start("T-MERGE", "merger", "s1")
    assert (blocked.action, blocked.reason) == (Action.BLOCKED, f"awaiting decision {held}")
    merging = got(root, "T-MERGE")
    assert merging["depends_on"] == [{"id": held, "status": "OPEN", "stage": "landing"}]
    assert (merging["state"], merging["awaiting_decisions"]) == ("AWAITING_DECISION", [held])
    implementing = got(root, "T-IMPL")
    assert (implementing["state"], implementing["awaiting_decisions"]) == ("READY", [])

    answer(root, held)

    assert offered(claims)[0]["T-MERGE"] == Action.MERGE


def test_a_landing_block_reaches_the_decision_the_brief_and_the_web(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1")
    held = raise_decision(root, "landing")

    blocked = ok(root, "decision", "block", held, "--landing", "--tasks", "T1")

    assert "T1 now wait on decision-landing for their landing" in blocked.stdout
    doc = yaml.safe_load(ok(root, "decision", "get", held, "--yaml").stdout)
    assert (doc["blocked_tasks"], doc["landing_blocked"]) == (["T1"], ["T1"])
    assert f"Depends On: {held} (landing)" in " ".join(ok(root, "task", "get", "T1").stdout.split())
    for view in ("full", "subagent"):
        brief = ok(root, "render", "T1", "--view", view).stdout
        assert f"### Landing held by\n- `{held}` (OPEN): landing?" in brief
    assert "## Holds\n- `T1`: its landing" in ok(root, "render", held).stdout
    client = TestClient(create_app(root))
    [row] = client.get("/api/nodes/T1").json()["dependency_details"]
    assert (row["id"], row["stage"], row["finished"]) == (held, "landing", False)
    [dependent] = client.get(f"/api/nodes/{held}").json()["dependent_details"]
    assert (dependent["id"], dependent["stage"]) == ("T1", "landing")
    [decision] = [d for d in client.get("/api/estate").json()["decisions"] if d["id"] == held]
    assert (decision["holds"], decision["landing"]) == (["T1"], ["T1"])

    assert "## Holds" not in ok(root, "render", raise_decision(root, "unheld")).stdout
    again = ok(root, "decision", "block", held, "--tasks", "T1")

    assert "T1 now wait on decision-landing for their next step" in again.stdout
    assert stage_of(root, "T1", held) == "claim"
    assert "## Holds\n- `T1`\n" in ok(root, "render", held).stdout + "\n"
    assert "Landing held by" not in ok(root, "render", "T1").stdout
    assert "Depends On: decision-landing\n" in ok(root, "task", "get", "T1").stdout


def test_a_node_named_in_both_blocks_and_blocks_landing_is_refused(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1")

    res = tm(root, "decision", "add", "Q?", "--blocks", "T1", "--blocks-landing", "T1")

    assert res.exit_code != 0
    assert "T1 named in both --blocks and --blocks-landing: name each once" in res.output
    assert claims.nodes.get_dependencies("T1") == []


def test_a_descendant_does_not_inherit_its_containers_landing_block(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "P", NodeKind.PLAN)
    merge_next(claims, "P-T", parent="P")
    landing = raise_decision(root, "plan-landing", "--blocks-landing", "P")

    found, waiting = offered(claims)
    snap = claims.snapshots.build()

    assert found["P-T"] == Action.MERGE
    assert [h for h in waiting if h.startswith("P-T:")] == []
    assert snap.inherited_edges("P-T") == []
    assert snap.inherited_edges("P") == [landing]
    assert snap.inherited_edges("P", landing=False) == []
    assert got(root, "P-T")["awaiting_decisions"] == []

    claim = raise_decision(root, "plan-claim", "--blocks", "P")

    assert f"P-T: awaiting decision {claim}" in offered(claims)[1]
    assert claims.snapshots.build().edge_owners("P-T") == {claim: "P"}
    details = TestClient(create_app(root)).get("/api/nodes/P-T").json()["dependency_details"]
    assert [(r["id"], r["stage"], r["inherited_from"]) for r in details] == [(claim, "claim", "P")]


def parked(claims: Claims, node_id: str, kind: JobKind) -> str:
    """A job of `kind` on `node_id` stopped for an agent, under the parked lease it keeps."""
    claims.runtime.acquire_lease(
        Lease(
            task_id=node_id,
            agent_id="runner",
            session_id="s1",
            branch_name=f"tm/{node_id}",
            ttl_seconds=600,
            action=Action.MERGE if kind == JobKind.LAND else Action.SYNC,
            token="parked",
        ),
        [],
    )
    created = claims.jobs.create(
        Job(
            kind=kind,
            node_id=node_id,
            repo="api",
            target="main",
            state=JobState.NEEDS_AGENT,
            step="gate",
            result={"reason": "conflict", "source": "tm/up"},
        )
    )
    claims.runtime.park(node_id)
    assert created.id is not None
    return created.id


def test_a_parked_landing_is_not_handed_over_while_a_decision_holds_it(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", status=Status.MERGING, claimed_from=Status.REVIEWED, outcome=Outcome.APPROVE)
    job = parked(claims, "T1", JobKind.LAND)
    held = raise_decision(root, "parked", "--blocks-landing", "T1")

    found, waiting = offered(claims)
    blocked = claims.start("T1", "merger", "s1")

    assert "T1" not in found
    assert f"T1: awaiting decision {held}" in waiting
    assert (blocked.action, blocked.reason) == (Action.BLOCKED, f"awaiting decision {held}")
    assert got(root, "T1")["state"] == "AWAITING_DECISION"
    assert stage_of(root, "T1", held) == "landing"

    answer(root, held)

    assert got(root, "T1")["state"] == "WAITING_MERGE_AGENT"
    assert offered(claims)[0] == {"T1": Action.MERGE}
    handed = claims.start("T1", "merger", "s1")
    assert (handed.action, handed.job) == (Action.MERGE, job)


def test_a_parked_sync_is_handed_over_whatever_decision_waits_on_its_node(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    job = parked(claims, "T1", JobKind.SYNC)
    raise_decision(root, "sync-landing", "--blocks-landing", "T1")

    assert offered(claims)[0] == {"T1": Action.SYNC}
    handed = claims.start("T1", "syncer", "s1")
    assert (handed.action, handed.job, handed.branch, handed.base) == (
        Action.SYNC,
        job,
        "main",
        "tm/up",
    )


def live_lease(claims: Claims, node_id: str) -> None:
    claims.runtime.acquire_lease(
        Lease(
            task_id=node_id,
            agent_id="worker",
            session_id="s1",
            branch_name=f"tm/{node_id}",
            ttl_seconds=600,
            action=Action.IMPLEMENT,
            token="mid-step",
        ),
        [],
    )


def running_job(claims: Claims, node_id: str) -> None:
    claims.jobs.create(Job(kind=JobKind.LAND, node_id=node_id, repo="api", target="main"))


@pytest.mark.parametrize("arrange", [live_lease, running_job], ids=["lease", "job"])
def test_every_block_on_a_node_mid_step_is_stored(
    tmp_path: Path, arrange: Callable[[Claims, str], None]
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", status=Status.MERGING, claimed_from=Status.REVIEWED)
    arrange(claims, "T1")
    assert claims.ops.busy("T1")

    added = raise_decision(root, "added", "--blocks", "T1")
    landing = raise_decision(root, "added-landing", "--blocks-landing", "T1")
    linked = raise_decision(root, "linked")
    ok(root, "decision", "block", linked, "--landing", "--tasks", "T1")
    depended = raise_decision(root, "depended")
    ok(root, "task", "depends", "T1", "--add", depended)

    stages = {d["id"]: d["stage"] for d in got(root, "T1")["depends_on"]}
    assert stages == {
        added: "claim",
        landing: "landing",
        linked: "landing",
        depended: "claim",
    }
    dropped = tm(root, "task", "depends", "T1", "--remove", depended)
    assert dropped.exit_code != 0 and "holds a live lease or a running job" in dropped.output
    ok(root, "decision", "unblock", linked, "--tasks", "T1")
    assert linked not in {d["id"] for d in got(root, "T1")["depends_on"]}


def test_a_block_raised_mid_step_holds_the_step_after_it(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", review=False, fix=False)
    step = claims.start("T1", "worker", "s1")
    assert step.action == Action.IMPLEMENT
    worked(claims, "T1")
    proved(claims, "T1")
    landing = raise_decision(root, "mid-landing", "--blocks-landing", "T1")

    assert claims.complete("T1", agent="worker", token=step.token) == Status.IMPLEMENTED

    assert f"T1: awaiting decision {landing}" in offered(claims)[1]
    answer(root, landing)
    assert offered(claims)[0] == {"T1": Action.MERGE}
    held = raise_decision(root, "mid-claim", "--blocks", "T1")
    assert f"T1: awaiting decision {held}" in offered(claims)[1]


def test_a_landing_block_leaves_the_reopen_it_does_not_hold(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", status=Status.DEFERRED)
    add(claims, "T2", status=Status.DEFERRED)
    raise_decision(root, "after-reopen", "--blocks-landing", "T1,T2")

    assert claims.reopen("T1", "start again") == Status.READY

    reopens = claims.ops.add_decision(
        "Reopen T2?", slug="reopen-t2", options=["go|Go|why|reopen"], blocks=["T2"]
    )
    claims.ops.answer_decision(reopens, option="go")
    assert stored(claims, "T2").status == Status.READY

    raise_decision(root, "before-reopen", "--blocks", "T2")
    claims.defer("T2", "later")
    with pytest.raises(OperationError, match="answer it first"):
        claims.reopen("T2", "start again")


def failed_and_answered(claims: Claims, node_id: str) -> str:
    """A FAILED node with no investigation left whose failed decision was answered with
    nothing done to it."""
    add(claims, node_id, status=Status.FAILED, investigations=1)
    decision = open_failed_decision(claims.ops, node_id, "its step failed", "")
    node = stored(claims, decision)
    for option in node.frontmatter["decision"]["options"]:
        option["effect"] = DecisionEffect.NONE.value
    claims.nodes.save_node(node)
    claims.ops.answer_decision(decision, option="abandon")
    return decision


def open_on(claims: Claims, node_id: str) -> list[str]:
    return [
        d
        for d in claims.nodes.get_dependencies(node_id)
        if stored(claims, d).status == DecisionStatus.OPEN
    ]


def test_a_landing_block_never_stands_in_for_a_failed_nodes_decision(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    failed_and_answered(claims, "F1")
    failed_and_answered(claims, "F2")
    landing = raise_decision(root, "f-landing", "--blocks-landing", "F1")
    claim = raise_decision(root, "f-claim", "--blocks", "F2")

    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=10)
    held: list[str] = json.loads(payload)["held"]

    assert [d for d in open_on(claims, "F1") if d != landing] != []
    assert open_on(claims, "F2") == [claim]
    assert f"F2: {OWNERS_FAILED}" not in held


def test_a_landing_block_alone_leaves_a_failed_node_held_as_the_owners(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "F1", status=Status.FAILED, investigations=1)
    raise_decision(root, "owner-landing", "--blocks-landing", "F1")

    assert f"F1: {OWNERS_FAILED}" in offered(claims)[1]


def red_target(claims: Claims, node_id: str, sha: str) -> None:
    claims.nodes.add_condition(
        Condition(
            node_id=node_id,
            idx=0,
            needs=f"red-target: api main at {sha[:12]} fails the 1 test(s)",
            command="true",
            stage=ConditionStage.LANDING,
        )
    )
    mark = {
        "repo": "api",
        "target": "main",
        "sha": sha,
        "since": "2000-01-01T00:00:00+00:00",
        "failing": ["suite.t"],
    }
    claims.jobs.create(
        Job(
            kind=JobKind.LAND,
            node_id=node_id,
            repo="api",
            target="main",
            state=JobState.EXPIRED,
            result={"red_target": mark},
        )
    )


def test_a_red_target_decision_holds_a_parked_landing_mid_step(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    sha = "b" * 40
    add(claims, "T1")
    red_target(claims, "T1", sha)
    live_lease(claims, "T1")

    [decision] = claims._escalate_red_targets()

    assert claims.nodes.get_blocked_by(decision) == ["T1"]
    add(claims, "T2")
    red_target(claims, "T2", sha)
    live_lease(claims, "T2")
    assert claims._escalate_red_targets() == []
    assert claims.nodes.get_blocked_by(decision) == ["T1", "T2"]


def spec_with(claims: Claims, *tasks: str) -> None:
    add(claims, "S", NodeKind.SPEC)
    add(claims, "S-P", NodeKind.PLAN, parent="S", merge=Merge.PARENT)
    for task in tasks:
        add(claims, task, parent="S-P")


def second_estate(tmp_path: Path) -> Path:
    """An empty estate beside its own clone of `api`, for a restore to name it."""
    (tmp_path / "second").mkdir()
    make_estate(tmp_path / "second", config=gated("api"))
    return tmp_path / "second" / "estate"


def test_export_and_restore_carry_a_landing_block(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    spec_with(claims, "S-P-a")
    landing = raise_decision(root, "z-landing", "--blocks-landing", "S-P-a")
    claim = raise_decision(root, "a-claim", "--blocks", "S-P-a")
    out = tmp_path / "export"

    ok(root, "export", str(out))

    plan = json.loads((out / "S-P.json").read_text())
    [task] = [t for p in plan["plans"] for t in p["tasks"] if t["id"] == "S-P-a"]
    assert task["depends_on"] == [claim, {"id": landing, "stage": "landing"}]
    restored = second_estate(tmp_path)
    ok(restored, "restore", str(out))
    assert {d["id"]: d["stage"] for d in got(restored, "S-P-a")["depends_on"]} == {
        claim: "claim",
        landing: "landing",
    }


def imported(root: Path, tmp_path: Path, dep: object) -> Result:
    document = tmp_path / "doc.json"
    document.write_text(
        json.dumps(
            {
                "spec": {"id": "S", "title": "S"},
                "plans": [
                    {
                        "id": "S-P",
                        "title": "P",
                        "tasks": [
                            {"id": "S-P-b", "title": "b"},
                            {"id": "S-P-c", "title": "c", "depends_on": [dep]},
                        ],
                    }
                ],
            }
        )
    )
    return tm(root, "import", "--file", str(document))


def test_an_import_takes_a_landing_block_on_a_decision_only(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    decision = raise_decision(root, "imported")

    on_work = imported(root, tmp_path, {"id": "S-P-b", "stage": "landing"})
    gated_edge = imported(root, tmp_path, {"id": "S-P-b", "gate": "REVIEWED"})

    assert on_work.exit_code != 0
    assert "S-P-c's landing waits on S-P-b, which is no decision" in on_work.output
    assert gated_edge.exit_code != 0 and "an edge carries no gate" in gated_edge.output
    assert claims.nodes.get_node("S-P-c") is None
    assert imported(root, tmp_path, {"id": decision, "stage": "landing"}).exit_code == 0
    assert stage_of(root, "S-P-c", decision) == "landing"


def finished_spec(claims: Claims, root: Path) -> tuple[str, str]:
    """A completed spec `Z` whose task's landing waited on two answered decisions: `shared`,
    which also holds the hot task `H` and so stays hot when `Z` is archived, and `inner`, which
    holds only that task and moves with it."""
    add(claims, "H")
    shared = raise_decision(root, "shared", "--blocks", "H")
    inner = raise_decision(root, "inner")
    for decision in (shared, inner):
        answer(root, decision)
    for node_id, kind, parent in (
        ("Z", NodeKind.SPEC, None),
        ("Z-P", NodeKind.PLAN, "Z"),
        ("Z-P-a", NodeKind.TASK, "Z-P"),
    ):
        add(claims, node_id, kind, parent=parent, status=Status.COMPLETED, merge=Merge.PARENT)
    for decision in (shared, inner):
        claims.nodes.add_relation(
            NodeRelation(
                source_id="Z-P-a",
                target_id=decision,
                relation_type=RelationType.DEPENDS_ON,
                stage=ConditionStage.LANDING,
            )
        )
    return shared, inner


def test_an_archived_landing_block_comes_back_with_its_spec(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    shared, inner = finished_spec(claims, root)

    archive_spec(root, "Z")

    archived = archive_path(root)
    assert rows(archived, "SELECT source_id, target_id, stage FROM external_relations") == [
        ("Z-P-a", shared, "landing")
    ]
    assert rows(
        archived, "SELECT source_id, target_id, stage FROM node_relations WHERE stage = 'landing'"
    ) == [("Z-P-a", inner, "landing")]
    decisions = TestClient(create_app(root)).get("/api/estate").json()["decisions"]
    landing = {d["id"]: d["landing"] for d in decisions}
    assert (landing[shared], landing[inner]) == (["Z-P-a"], ["Z-P-a"])
    unarchive_spec(root, "Z")
    assert stage_of(root, "Z-P-a", shared) == stage_of(root, "Z-P-a", inner) == "landing"


def at_schema_13(db: Path, *tables: str) -> None:
    """`db` as schema 13 wrote it: no `stage` on `tables`, no finding `tip` or ruling, and no
    lease `investigate_hash`."""
    with closing(sqlite3.connect(db)) as conn:
        for table in tables:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN stage")
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.execute("ALTER TABLE node_findings DROP COLUMN tip")
        conn.execute("PRAGMA user_version = 13")
        conn.commit()


def rows(db: Path, query: str, *args: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(query, args).fetchall()


def test_tm_db_migrate_from_schema_13_keeps_a_live_lease_and_every_edge_on_its_claim(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    finished_spec(claims, root)
    archive_spec(root, "Z")
    add(claims, "T1")
    step = claims.start("T1", "agent-a", "s1")
    raise_decision(root, "hot", "--blocks-landing", "T1")
    claims.nodes.db.close()
    state_db = root / ".taskmanager" / "state.db"
    at_schema_13(state_db, "node_relations")
    at_schema_13(archive_path(root), "node_relations", "external_relations")
    leases = rows(state_db, "SELECT * FROM leases")

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert f"from schema 13 to {STATE_SCHEMA_VERSION}" in migrated
    assert "Kept the lease of T1 (agent-a)" in migrated
    assert rows(state_db, "PRAGMA user_version") == [(STATE_SCHEMA_VERSION,)] == [(25,)]
    assert rows(state_db, "SELECT * FROM leases") == [(*lease, None, lease[6]) for lease in leases]
    assert set(rows(state_db, "SELECT stage FROM node_relations")) == {("claim",)}
    assert rows(archive_path(root), "SELECT stage FROM external_relations") == [("claim",)]
    fresh = sqlite3.connect(":memory:")
    try:
        fresh.executescript(STATE_SCHEMA_SQL)
        schema = "SELECT sql FROM sqlite_master WHERE name = 'node_relations'"
        assert rows(state_db, schema) == fresh.execute(schema).fetchall()
    finally:
        fresh.close()
    assert step.token is not None
    worked(claims, "T1")
    ok(root, "verify", "run", "T1", "--ref", "tm/T1")
    ok(root, "task", "complete", "T1", "--agent", "agent-a", "--token", step.token)


def test_a_restore_takes_an_archive_written_before_the_stage(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    shared, inner = finished_spec(claims, root)
    archive_spec(root, "Z")
    out = tmp_path / "export"
    ok(root, "export", str(out))
    with closing(sqlite3.connect(out / "archive.db")) as conn:
        for table in ("node_relations", "external_relations"):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN stage")
        conn.commit()

    restored = second_estate(tmp_path)
    ok(restored, "restore", str(out))

    archived = archive_path(restored)
    assert rows(archived, "SELECT source_id, target_id, stage FROM external_relations") == [
        ("Z-P-a", shared, "claim")
    ]
    assert rows(archived, "SELECT stage FROM node_relations WHERE target_id = ?", inner) == [
        ("claim",)
    ]
    assert {r[0] for r in rows(archived, "SELECT id FROM nodes")} == {"Z", "Z-P", "Z-P-a", inner}
