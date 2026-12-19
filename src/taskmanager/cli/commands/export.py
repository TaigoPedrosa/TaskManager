import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import typer
from rich import print

from taskmanager.cli.app import app
from taskmanager.cli.common import (
    EXPORT_FORMAT,
    MACHINE_LOCAL_KEYS,
    _get_container,
    _get_root,
    _user_errors,
)
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lifecycle import advance
from taskmanager.core.models import Node
from taskmanager.core.status import IN_STEP, ConditionStage, Event, JobKind
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.utils import to_db_timestamp
from taskmanager.engine import guides, stores
from taskmanager.engine.archive import completion_times
from taskmanager.engine.claims import LIVE_JOBS, Claims
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.snapshot import apply_cycle, cycle_of
from taskmanager.engine.stores import COLD
from taskmanager.renderers.importers.jobs import LANDINGS_KEY


def _export_dependencies(node_repo: NodeRepository, node_id: str) -> list[str | dict[str, str]]:
    """Each dependency by id, sorted; one that holds only the landing as `{id, stage}`."""
    landing = set(node_repo.landing_dependencies(node_id))
    return [
        {"id": d, "stage": ConditionStage.MERGE.value} if d in landing else d
        for d in sorted(node_repo.get_dependencies(node_id))
    ]


def _export_landings(job_repo: JobRepository, node_id: str) -> list[dict[str, Any]]:
    """The node's landing jobs that ended, oldest first, with every time they recorded."""
    return [
        {
            "id": j.id,
            "repo": j.repo,
            "target": j.target,
            "state": j.state.value,
            "started_at": to_db_timestamp(j.started_at) if j.started_at else None,
            "ended_at": to_db_timestamp(j.ended_at) if j.ended_at else None,
            "heartbeat": to_db_timestamp(j.heartbeat),
            "phases": [p.model_dump(mode="json") for p in j.phases],
        }
        for j in job_repo.for_node(node_id)
        if j.kind == JobKind.MERGE and j.state not in LIVE_JOBS
    ]


def _export_node(
    node_repo: NodeRepository, job_repo: JobRepository, node: Node, supersedes: list[str]
) -> dict[str, Any]:
    return {
        "id": node.id,
        "kind": node.kind.value,
        "title": node.title,
        "status": node.status.value,
        "priority": node.priority,
        "ordinal": node.ordinal,
        "target_repo": node.target_repo,
        "acceptable_models": node.acceptable_models,
        "frontmatter": node.frontmatter,
        "review": node.review,
        "fix": node.fix,
        "merge": node.merge.value,
        "requires": node.requires,
        "merge_order": node.merge_order,
        "branch": node.branch,
        "outcome": node.outcome.value if node.outcome else None,
        "verdict": node.verdict,
        "fix_for": node.fix_for.value if node.fix_for else None,
        "review_cycles": node.review_cycles,
        "merge_attempts": node.merge_attempts,
        "step_failures": node.step_failures,
        "on_target": node.on_target,
        "investigations": node.investigations,
        "resume_at": node.resume_at.value if node.resume_at else None,
        "fix_disputed": node.fix_disputed,
        "resync": node.resync,
        "depends_on": _export_dependencies(node_repo, node.id),
        "supersedes": supersedes,
        "conditions": [
            {"needs": c.needs, "command": c.command, "stage": c.stage.value}
            for c in node_repo.get_conditions(node.id)
        ],
        "sections": [
            {"key": s.section_key, "ordinal": s.ordinal, "header": s.header, "content": s.content}
            for s in node_repo.get_all_sections(node.id)
        ],
        "verifications": [
            {
                "type": v.verification_type.value,
                "target_path": v.target_path,
                "expected_pattern": v.expected_pattern,
                "codegraph_query_json": v.codegraph_query_json,
            }
            for v in node_repo.get_verifications(node.id)
        ],
        "findings": [
            f.model_dump(mode="json", exclude={"node_id"}) for f in node_repo.get_findings(node.id)
        ],
        "notes": [
            n.model_dump(mode="json", exclude={"node_id"}) for n in node_repo.get_notes(node.id)
        ],
        "verification_results": [
            r.model_dump(mode="json", exclude={"node_id"})
            for r in node_repo.get_verification_results(node.id)
        ],
        LANDINGS_KEY: _export_landings(job_repo, node.id),
    }


def _export_file_name(node_id: str, prefix: str = "") -> str:
    # Percent-encoding is injective and leaves no separator, so a stored id of any shape names
    # a file inside the export directory and two ids never share one.
    return f"{prefix}{quote(node_id, safe='')}.json"


@app.command("export")
def export_cmd(
    directory: Path,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write the whole database as importable JSON: one file per plan and one per spec.

    The timestamps are a DONE node's `completed_at` and the times each ended landing
    recorded, all stored, so two exports of the same state are byte-identical: commit the
    directory and its history is a diff of what changed.
    `tm restore <dir>` rebuilds a database from it.
    """
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    job_repo = container.get(JobRepository)

    documents: dict[str, dict[str, Any]] = {}

    def dump(name: str, doc: dict[str, Any]) -> None:
        documents[name] = doc

    with _user_errors():
        claims = Claims.open(root)
        try:
            caps = claims.caps
        finally:
            claims.close()
        settings = ConfigStore(root).document()
    superseded: dict[str, list[str]] = {}
    for new, old in node_repo.relations(RelationType.SUPERSEDES):
        superseded.setdefault(new, []).append(old)
    completed_at = completion_times(node_repo.list_nodes(), container.get(LedgerRepository))

    def entry(node: Node) -> dict[str, Any]:
        if node.status in IN_STEP:
            # An export holds only stable states and a lease never leaves its machine, so the
            # node is written as a blocked release would leave it; sensitivity and findings only
            # pick a next step, never where a release returns.
            released = advance(
                cycle_of(node, sensitive=False, findings=[]), Event.RELEASE_BLOCKED, caps
            )
            node = apply_cycle(node, released)
        doc = _export_node(node_repo, job_repo, node, sorted(superseded.get(node.id, [])))
        if node.id in completed_at:
            doc["completed_at"] = to_db_timestamp(completed_at[node.id])
        return doc

    dump("_format.json", EXPORT_FORMAT)
    specs = {n.id: n for n in node_repo.list_nodes(kind=NodeKind.SPEC)}
    tasks = node_repo.list_nodes(kind=NodeKind.TASK)
    plans = node_repo.list_nodes(kind=NodeKind.PLAN)
    decisions = sorted(node_repo.list_nodes(kind=NodeKind.DECISION), key=lambda n: n.id)
    if decisions:
        dump("_decisions.json", {"decisions": [entry(d) for d in decisions]})
    for plan in plans:
        children = set(node_repo.get_children(plan.id))
        plan_doc = entry(plan)
        plan_doc["tasks"] = [entry(t) for t in tasks if t.id in children]
        owner = next((sid for sid in sorted(specs) if plan.id in node_repo.get_children(sid)), None)
        dump(
            _export_file_name(plan.id),
            {
                "spec": {"id": owner, "title": specs[owner].title} if owner else None,
                "plans": [plan_doc],
            },
        )
    for spec_id in sorted(specs):
        spec_doc: dict[str, Any] = {"spec": entry(specs[spec_id])}
        children = set(node_repo.get_children(spec_id))
        # Import accepts tasks straight under a spec, or under nothing; the archive keeps both.
        if spec_tasks := [entry(t) for t in tasks if t.id in children]:
            spec_doc["tasks"] = spec_tasks
        dump(_export_file_name(spec_id, prefix="_spec-"), spec_doc)
    parented = {c for n in [*specs.values(), *plans] for c in node_repo.get_children(n.id)}
    if lone := [entry(t) for t in tasks if t.id not in parented]:
        dump("_tasks.json", {"tasks": lone})
    if settings is not None:
        dump("_config.json", {k: v for k, v in settings.items() if k not in MACHINE_LOCAL_KEYS})

    directory.mkdir(parents=True, exist_ok=True)
    # Restore reads every *.json, so a file an earlier export wrote and this one no longer emits
    # would be imported as current state. Only a directory carrying the export marker is swept:
    # any other json in it belongs to someone else.
    if (directory / "_format.json").is_file():
        for stale in directory.glob("*.json"):
            stale.unlink()
        shutil.rmtree(directory / "guides", ignore_errors=True)
    for name, doc in documents.items():
        (directory / name).write_text(
            json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    for role in guides.roles(root):
        (directory / "guides").mkdir(exist_ok=True)
        (directory / "guides" / f"{role}.md").write_text(
            guides.read(root, role) or "", encoding="utf-8"
        )
    assets_src = root / ".taskmanager" / "assets"
    if assets_src.is_dir():
        assets_dst = directory / "assets"
        assets_dst.mkdir(parents=True, exist_ok=True)
        for f in sorted(assets_src.iterdir()):
            if f.is_file():
                (assets_dst / f.name).write_bytes(f.read_bytes())
    for store in COLD:
        held, cold_copy = stores.path(root, store), directory / store.file
        cold_copy.unlink(missing_ok=True)
        if held.exists():
            # The WAL holds recent writes the file copy would otherwise miss.
            with closing(sqlite3.connect(held)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            shutil.copyfile(held, cold_copy)
    print(f"[green]Exported {len(plans)} plans and {len(specs)} specs to {directory}[/green]")
