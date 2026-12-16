"""Bodies for many nodes built from one `DisplayView`, and the diff between two as protocol
items. `build_bodies` reads sections, jobs and verification results in one bulk query each; every
other part -- the node itself, its relations, its verifications, its conditions, its lease -- comes
from the snapshot's own bulk read, so the statement count never grows with how many ids are asked
for."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Condition, Job, Lease, Node, NodeSection
from taskmanager.core.status import ConditionStage, DecisionStatus, JobKind
from taskmanager.db.cache_repo import CacheRepository, _command_hash
from taskmanager.db.graph_reader import GraphData
from taskmanager.db.job_repo import _COLUMNS as _JOB_COLUMNS
from taskmanager.db.job_repo import JobRepository, _row_to_job
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.assets import ASSET_NAME_RE
from taskmanager.engine.chains import base_chain, merge_chain, satisfied
from taskmanager.engine.decisions.model import answered_decisions
from taskmanager.engine.snapshot import (
    DisplayView,
    chain_holder,
    knot_cycle,
    phase_of,
    stored_status,
    waits_on,
)
from taskmanager.web.steps import steps_of

# The body keys a session's `bodies` map replaces whole on change; `sections` diffs one key at a
# time instead, so it is handled separately in `body_items`.
_BODY_PARTS = (
    "node",
    "display",
    "phase",
    "dependency_details",
    "dependent_details",
    "verifications",
    "conditions",
    "findings",
    "notes",
    "decisions",
    "steps",
    "jobs",
    "lease",
    "wait_cycle",
)


@dataclass(frozen=True)
class BodyRepos:
    """What `build_bodies` needs beyond the `DisplayView` it is handed: the tables a snapshot's
    bulk read leaves out (sections, and every job regardless of state -- the snapshot keeps only
    the live ones), the condition cache and its TTL, and the attachments directory."""

    node_repo: NodeRepository
    job_repo: JobRepository
    cache: CacheRepository
    condition_ttl: int
    assets_dir: Path
    store: str = "h"


def lifecycle_fields(n: Node, view: DisplayView) -> dict[str, Any]:
    # Read through stored_status so a node saved under an old name shows its new one.
    status = {"status": stored_status(n).value, "display": view.display(n)}
    if n.kind == NodeKind.DECISION:
        # A decision has no cycle: it is never claimed, reviewed, fixed or landed.
        return status
    return {
        **status,
        "phase": phase_of(n),
        "review": n.review,
        "fix": n.fix,
        "merge": n.merge.value,
        "outcome": n.outcome.value if n.outcome else None,
        "verdict": n.verdict,
        "fix_for": n.fix_for.value if n.fix_for else None,
        "claimed_from": n.claimed_from.value if n.claimed_from else None,
        "review_cycles": n.review_cycles,
        "review_counted": n.review_counted,
        "merge_attempts": n.merge_attempts,
        "step_failures": n.step_failures,
        "investigations": n.investigations,
        "resume_at": n.resume_at.value if n.resume_at else None,
        "fix_disputed": n.fix_disputed,
        "resync": n.resync,
        "branch": n.branch or f"tm/{n.id}",
        "requires": n.requires,
        "merge_order": n.merge_order,
        "merge_chain": merge_chain(view.snapshot, n.id),
        # The chain's last entry names the branch it lands on at the top, not the sentinel.
        "base_chain": [*base_chain(view.snapshot, n.id)[:-1], view.snapshot.nodes[n.id].top],
        "superseded_by": view.superseded_by(n.id),
    }


def _finished(view: DisplayView, source_id: str, target: Node) -> bool:
    if target.kind == NodeKind.DECISION:
        return stored_status(target) != DecisionStatus.OPEN
    nodes = view.snapshot.nodes
    return (
        source_id in nodes and target.id in nodes and satisfied(view.snapshot, source_id, target.id)
    )


def _relation_row(
    view: DisplayView, all_nodes: dict[str, Node], rel_id: str, finished: bool
) -> dict[str, Any]:
    rel = all_nodes.get(rel_id)
    return {
        "id": rel_id,
        "title": rel.title if rel else None,
        "kind": rel.kind.value if rel else None,
        "status": view.display(rel) if rel else None,
        # A missing node blocks.
        "finished": rel is not None and finished,
    }


def dependency_details(
    node_id: str, view: DisplayView, all_nodes: dict[str, Node], deps: list[str]
) -> list[dict[str, Any]]:
    rows = []
    for dep_id in deps:
        dep = all_nodes.get(dep_id)
        rows.append(
            _relation_row(
                view, all_nodes, dep_id, dep is not None and _finished(view, node_id, dep)
            )
            | {"stage": _stage(view, node_id, dep_id)}
        )
    # What a container waits on its children wait on too, and a migration writer waits
    # behind its chain's holder: both are named, marked as edges not its own.
    snap = view.snapshot
    node = all_nodes.get(node_id)
    if node is None or node_id not in snap.nodes:
        return rows
    work, decisions = waits_on(snap, node)
    owners = snap.edge_owners(node_id)
    for dep_id, owner in owners.items():
        if owner != node_id and dep_id in snap.nodes:
            row = _relation_row(
                view, all_nodes, dep_id, dep_id not in work and dep_id not in decisions
            )
            rows.append(row | {"stage": ConditionStage.CLAIM.value, "inherited_from": owner})
    holder = chain_holder(snap, node)
    if holder is not None and holder not in owners:
        rows.append(
            _relation_row(view, all_nodes, holder, False) | {"migration_chain": node.target_repo}
        )
    return rows


def dependent_details(
    node_id: str, view: DisplayView, all_nodes: dict[str, Node], blocked_by: list[str]
) -> list[dict[str, Any]]:
    node = all_nodes.get(node_id)
    return [
        _relation_row(view, all_nodes, src_id, node is not None and _finished(view, src_id, node))
        | {"stage": _stage(view, src_id, node_id)}
        for src_id in blocked_by
    ]


def _stage(view: DisplayView, source_id: str, target_id: str) -> str:
    landing = view.snapshot.landing_edge(source_id, target_id)
    return (ConditionStage.MERGE if landing else ConditionStage.CLAIM).value


def lease_dict(lease: Lease | None) -> dict[str, Any] | None:
    if lease is None:
        return None
    return {
        "agent_id": lease.agent_id,
        "last_heartbeat": lease.last_heartbeat.isoformat(),
        "claim_ready_at": lease.claim_ready_at.isoformat() if lease.claim_ready_at else None,
    }


def attachment_size(assets_dir: Path, asset_name: str) -> int | None:
    # Same asset-name check and containment check as the asset-serving route: a frontmatter
    # attachment entry is untrusted, so a crafted or corrupted one reads as missing rather than
    # stat'd wherever it points.
    if not ASSET_NAME_RE.fullmatch(asset_name):
        return None
    resolved = assets_dir.resolve()
    candidate = (resolved / asset_name).resolve()
    if not candidate.is_relative_to(resolved):
        return None
    try:
        return candidate.stat().st_size
    except OSError:
        return None


def attachments_with_size(
    assets_dir: Path, attachments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        {**a, "size_bytes": attachment_size(assets_dir, a.get("asset", ""))} for a in attachments
    ]


def frontmatter_with_attachment_sizes(
    assets_dir: Path, frontmatter: dict[str, Any]
) -> dict[str, Any]:
    attachments = frontmatter.get("attachments")
    if not attachments:
        return frontmatter
    return {**frontmatter, "attachments": attachments_with_size(assets_dir, attachments)}


def _bulk_sections(node_repo: NodeRepository, ids: Sequence[str]) -> dict[str, list[NodeSection]]:
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with node_repo.db.get_state_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT node_id, section_key, ordinal, header, content
            FROM node_sections
            WHERE node_id IN ({placeholders})
            ORDER BY node_id ASC, ordinal ASC
            """,
            tuple(ids),
        ).fetchall()
    sections: dict[str, list[NodeSection]] = {}
    for r in rows:
        sections.setdefault(r[0], []).append(
            NodeSection(node_id=r[0], section_key=r[1], ordinal=r[2], header=r[3], content=r[4])
        )
    return sections


def bulk_steps(
    node_repo: NodeRepository, ids: Sequence[str], store: str = "h"
) -> dict[str, list[dict[str, Any]]]:
    events = LedgerRepository(node_repo.db).events_of(ids)
    return {node_id: steps_of(found, store) for node_id, found in events.items()}


def job_body(job: Job) -> dict[str, Any]:
    # The panel reads only a command job's `result.command`; the rest of a result is a verify
    # report or a stop's detail that no reader draws.
    body = job.model_dump(mode="json", exclude={"node_id", "worktree", "pid", "result"})
    if job.kind is JobKind.COMMAND:
        body["result"] = {"command": job.result["command"]}
    return body


def bulk_jobs(job_repo: JobRepository, ids: Sequence[str]) -> dict[str, list[Job]]:
    # `GraphData.jobs` keeps only the live ones (what discovery needs); a body shows every job a
    # node ever ran, so this reads the table itself rather than the snapshot's bulk read.
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with job_repo.db.get_state_connection() as conn:
        rows = conn.execute(
            f"SELECT {_JOB_COLUMNS} FROM jobs WHERE node_id IN ({placeholders}) ORDER BY rowid ASC",
            tuple(ids),
        ).fetchall()
    jobs: dict[str, list[Job]] = {}
    for r in rows:
        job = _row_to_job(r)
        jobs.setdefault(job.node_id, []).append(job)
    return jobs


def _condition_result(
    cached: dict[tuple[str, int], tuple[str, int]], node_id: str, condition: Condition
) -> int | None:
    entry = cached.get((node_id, condition.idx))
    if entry is None:
        return None
    command_hash, exit_code = entry
    return exit_code if command_hash == _command_hash(condition.command) else None


def dependency_maps(data: GraphData) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    deps_by_source: dict[str, list[str]] = {}
    blocked_by_target: dict[str, list[str]] = {}
    for source, target in data.relations[RelationType.DEPENDS_ON]:
        deps_by_source.setdefault(source, []).append(target)
        blocked_by_target.setdefault(target, []).append(source)
    return deps_by_source, blocked_by_target


def decisions_reader(data: GraphData) -> Callable[[str], list[dict[str, Any]]]:
    """A node's answered decisions (its own and its ancestors' waits), read from the graph in hand."""
    parents = {child: parent for parent, child in data.relations[RelationType.CONTAINS]}
    edges: dict[str, list[tuple[str, bool]]] = {}
    for source, target in data.relations[RelationType.DEPENDS_ON]:
        edges.setdefault(source, []).append((target, (source, target) in data.landing_edges))

    def of(node_id: str) -> list[dict[str, Any]]:
        return answered_decisions(
            node_id, parents.get, lambda owner: edges.get(owner, []), data.nodes.get
        )

    return of


def _row_status(node_part: dict[str, Any]) -> dict[str, Any]:
    # The row's own two fields at the body's top level, so a node opened without its row loaded
    # (a decision link's target) never falls back to its stored status.
    return {"display": node_part["display"], "phase": node_part.get("phase")}


def refresh_relations(
    view: DisplayView, data: GraphData, bodies: Mapping[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """`dependency_details`, `dependent_details`, `decisions`, and `node` with every one of its own
    `lifecycle_fields` (display, phase, merge_chain, base_chain, ...) and the top-level display
    and phase, recomputed for a watched body whose `rev` did not move. All of it reads the view
    already built for this rebuild, at no query cost, and a neighbour landing or a chain's holder
    or merge target changing can move any of these fields with this node's own row untouched.
    `lifecycle_fields` is one function, so a field added there is refreshed here too, rather than
    named again by hand."""
    deps_by_source, blocked_by_target = dependency_maps(data)
    decisions_of = decisions_reader(data)
    parts: dict[str, dict[str, Any]] = {}
    for node_id, body in bodies.items():
        node = data.nodes.get(node_id)
        if node is None:
            continue
        node_part = {**body["node"], **lifecycle_fields(node, view)}
        parts[node_id] = {
            "node": node_part,
            **_row_status(node_part),
            "dependency_details": dependency_details(
                node_id, view, data.nodes, deps_by_source.get(node_id, [])
            ),
            "dependent_details": dependent_details(
                node_id, view, data.nodes, blocked_by_target.get(node_id, [])
            ),
            "decisions": decisions_of(node_id),
        }
    return parts


def build_bodies(
    view: DisplayView, ids: Sequence[str], *, repos: BodyRepos
) -> dict[str, dict[str, Any]]:
    data = view.snapshot.graph_data()
    wanted = list(dict.fromkeys(i for i in ids if i in data.nodes))
    if not wanted:
        return {}
    deps_by_source, blocked_by_target = dependency_maps(data)
    sections = _bulk_sections(repos.node_repo, wanted)
    jobs = bulk_jobs(repos.job_repo, wanted)
    last = repos.node_repo.last_verification_results(wanted)
    steps = bulk_steps(repos.node_repo, wanted, repos.store)
    cached_conditions = repos.cache.all_conditions(repos.condition_ttl)
    decisions_of = decisions_reader(data)

    bodies: dict[str, dict[str, Any]] = {}
    for node_id in wanted:
        node = data.nodes[node_id]
        node_part = {
            "id": node.id,
            "kind": node.kind.value,
            "title": node.title,
            **lifecycle_fields(node, view),
            "priority": node.priority,
            "ordinal": node.ordinal,
            "target_repo": node.target_repo,
            "acceptable_models": node.acceptable_models,
            "frontmatter": frontmatter_with_attachment_sizes(repos.assets_dir, node.frontmatter),
        }
        bodies[node_id] = {
            "node": node_part,
            **_row_status(node_part),
            "dependency_details": dependency_details(
                node_id, view, data.nodes, deps_by_source.get(node_id, [])
            ),
            "dependent_details": dependent_details(
                node_id, view, data.nodes, blocked_by_target.get(node_id, [])
            ),
            "sections": [
                {
                    "key": s.section_key,
                    "header": s.header,
                    "content": s.content,
                    "ordinal": s.ordinal,
                }
                for s in sections.get(node_id, [])
            ],
            "verifications": [
                {
                    "id": v.id,
                    "verification_type": v.verification_type.value,
                    "target_path": v.target_path,
                    "expected_pattern": v.expected_pattern,
                    "last": (r.last() if (r := last.get((node_id, v.row_key))) else None),
                }
                for v in data.verifications.get(node_id, [])
            ],
            "conditions": [
                {
                    "idx": c.idx,
                    "needs": c.needs,
                    "command": c.command,
                    "stage": c.stage.value,
                    "last_result": _condition_result(cached_conditions, node_id, c),
                }
                for c in data.conditions.get(node_id, [])
            ],
            "findings": [
                f.model_dump(mode="json", exclude={"node_id"})
                for f in data.findings.get(node_id, [])
            ],
            "notes": [n.text for n in data.notes.get(node_id, [])],
            "decisions": decisions_of(node_id),
            "steps": steps.get(node_id, []),
            "jobs": [job_body(j) for j in jobs.get(node_id, [])],
            "lease": lease_dict(data.leases.get(node_id)),
            "wait_cycle": knot_cycle(view.snapshot, node_id),
        }
    return bodies


def body_items(
    node_id: str, old: dict[str, Any] | None, new: dict[str, Any]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    old_sections = {s["key"]: s for s in old["sections"]} if old is not None else {}
    new_sections = {s["key"]: s for s in new["sections"]}
    for key in sorted(old_sections.keys() | new_sections.keys()):
        before, after = old_sections.get(key), new_sections.get(key)
        if before == after:
            continue
        section = (
            {"header": after["header"], "content": after["content"], "ordinal": after["ordinal"]}
            if after is not None
            else None
        )
        items.append({"op": "section", "id": node_id, "key": key, "section": section})
    for part in _BODY_PARTS:
        if old is not None and old.get(part) == new.get(part):
            continue
        items.append({"op": "body", "id": node_id, "part": part, "value": new.get(part)})
    return items
