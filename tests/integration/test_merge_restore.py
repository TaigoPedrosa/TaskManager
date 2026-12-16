"""Restoring an export written at the format before the merge words yields the estate `tm db
migrate` yields on the same stored shapes."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.closing import closed_with_test
from support.schemas import migrated_through_every_step

from integration.flow_estate import copied
from integration.merge_fixture import DONE, LAND_STEPS, OWED, build, state_db
from integration.test_investigate_upgrade import ok, rows
from taskmanager.core.enums import NodeKind
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository

PREVIOUS_FORMAT = {"format": "tm-lifecycle", "version": 8}
NODES = [DONE, *OWED]
NODE_COLUMNS = (
    "id, kind, title, status, on_target, claimed_from, resume_at, outcome, land_order, "
    "frontmatter_json"
)
FINDING_COLUMNS = "number, source, severity, at, breaks"


def _old_estate(dest: Path) -> Path:
    return copied("merge-migrate", build, dest, prove=False)


@pytest.fixture
def migrated(tmp_path: Path) -> Path:
    estate = _old_estate(tmp_path / "migrated")
    ok(estate, "db", "migrate")
    assert migrated_through_every_step(state_db(estate))
    return estate


@pytest.fixture
def restored(tmp_path: Path) -> Path:
    export = tmp_path / "export"
    _write_export(_old_estate(tmp_path / "old"), export)
    target = copied("merge-restore-target", lambda _: None, tmp_path / "target", prove=False)
    ok(target, "restore", str(export))
    return target


def _write_export(estate: Path, export: Path) -> None:
    """The export a tm that said "land" wrote of `estate`: each node under the keys, statuses,
    stages, sources and steps it stored."""
    export.mkdir()
    (export / "_format.json").write_text(json.dumps(PREVIOUS_FORMAT))
    config = yaml.safe_load((estate / ".taskmanager" / "config.yaml").read_text())
    (export / "_config.json").write_text(json.dumps(config))
    db_file = state_db(estate)
    with closing(sqlite3.connect(db_file)) as conn:
        conn.row_factory = sqlite3.Row
        for node_id in NODES:
            row = conn.execute(
                f"SELECT {NODE_COLUMNS} FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            node: dict[str, Any] = {
                "id": row["id"],
                "kind": row["kind"],
                "title": row["title"],
                "status": row["status"],
                "on_target": bool(row["on_target"]),
                "claimed_from": row["claimed_from"],
                "resume_at": row["resume_at"],
                "outcome": row["outcome"],
                "frontmatter": json.loads(row["frontmatter_json"] or "{}"),
                "sections": [
                    {
                        "key": s["section_key"],
                        "ordinal": s["ordinal"],
                        "header": s["header"],
                        "content": s["content"],
                    }
                    for s in conn.execute(
                        "SELECT * FROM node_sections WHERE node_id = ?", (node_id,)
                    )
                ],
                "conditions": [
                    {"needs": c["needs"], "command": c["command"], "stage": c["stage"]}
                    for c in conn.execute(
                        "SELECT * FROM node_conditions WHERE node_id = ?", (node_id,)
                    )
                ],
                "findings": [
                    {k: f[k] for k in ("number", "source", "severity", "at", "breaks")}
                    for f in conn.execute(
                        "SELECT * FROM node_findings WHERE node_id = ?", (node_id,)
                    )
                ],
                "landings": [
                    {
                        "id": j["id"],
                        "repo": j["repo"],
                        "target": j["target"],
                        "state": "failed",
                        "heartbeat": j["heartbeat"],
                        "phases": json.loads(j["phases_json"] or "[]"),
                    }
                    for j in conn.execute(
                        "SELECT * FROM jobs WHERE node_id = ? AND kind = 'land'", (node_id,)
                    )
                ],
            }
            if row["land_order"]:
                node["land_order"] = json.loads(row["land_order"])
            document = (
                {"spec": node}
                if row["kind"] == "spec"
                else (
                    {"spec": None, "plans": [node]} if row["kind"] == "plan" else {"tasks": [node]}
                )
            )
            (export / f"{node_id}.json").write_text(json.dumps(document))


def _decisions(root: Path) -> dict[str, str]:
    repo = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    return {d.id: d.title for d in repo.list_nodes(kind=NodeKind.DECISION)}


def _steps(phases: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    return [(p["step"], [part["name"] for part in p["parts"]]) for p in phases]


def _shape(root: Path) -> dict[str, Any]:
    db_file = state_db(root)
    ids = ", ".join(f"'{n}'" for n in NODES)
    jobs = {
        job_id: (kind, _steps(json.loads(phases)))
        for job_id, kind, phases in rows(
            db_file,
            f"SELECT id, kind, phases_json FROM jobs WHERE id IN "
            f"({', '.join(repr(j) for j in LAND_STEPS)}) ORDER BY id",
        )
    }
    config = yaml.safe_load((root / ".taskmanager" / "config.yaml").read_text())
    return {
        "nodes": rows(
            db_file,
            f"SELECT id, kind, status, on_target, claimed_from, resume_at, outcome, "
            f"merge_order, frontmatter_json FROM nodes WHERE id IN ({ids}) ORDER BY id",
        ),
        "conditions": rows(
            db_file, f"SELECT node_id, needs, stage FROM node_conditions WHERE node_id IN ({ids})"
        ),
        "findings": rows(
            db_file,
            f"SELECT node_id, source, severity, at, breaks FROM node_findings "
            f"WHERE node_id IN ({ids}) ORDER BY node_id, number",
        ),
        "merge sections": rows(
            db_file,
            f"SELECT node_id, content FROM node_sections WHERE section_key = 'merge' "
            f"AND node_id IN ({ids}) ORDER BY node_id",
        ),
        "jobs": jobs,
        "decisions": _decisions(root),
        "after_merge": config["repos"]["core"].get("after_merge"),
    }


def test_a_restored_previous_export_yields_the_estate_tm_db_migrate_yields(
    migrated: Path, restored: Path
) -> None:
    expected = _shape(migrated)
    actual = _shape(restored)

    assert expected["after_merge"] == "true"
    assert {n[0]: n[2] for n in expected["nodes"]} == dict.fromkeys(NODES, "DONE")
    assert set(expected["decisions"]) == {f"decision-owed-review-{n}" for n in OWED}
    assert expected["jobs"]["land-push"] == (
        "merge",
        [("merge-ref", []), ("merge", ["after_merge", "push"])],
    )
    assert actual == expected
