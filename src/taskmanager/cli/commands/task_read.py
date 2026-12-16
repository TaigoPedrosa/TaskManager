import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from dishka import Container
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import task_app
from taskmanager.cli.common import (
    _STATE_OPTION,
    _claims,
    _emit,
    _get_container,
    _get_root,
    _list_rows,
    _node_row,
    _pick_fields,
    _refusing,
    _stderr,
    _view,
)
from taskmanager.core.enums import CONTAINERS, NodeKind, RenderView
from taskmanager.core.lifecycle import next_action
from taskmanager.core.lockscope import lock_domain
from taskmanager.core.models import Lease, Node, backup_of
from taskmanager.core.status import (
    Action,
    ConditionStage,
    DisplayStatus,
    JobKind,
    JobState,
    Status,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.chains import merge_chain
from taskmanager.engine.snapshot import SnapshotBuilder, knot_cycle, stored_status, waits_on
from taskmanager.renderers.markdown import MarkdownRenderer


def _task_spec_id(node_repo: NodeRepository, task_id: str) -> str | None:
    """The spec that owns a task, walking up through any number of nested plans, or None when
    no ancestor is a spec -- what `--spec none` filters for."""
    return node_repo.get_ancestor_of_kind(task_id, NodeKind.SPEC)


def _stage(dep: str, landing: set[str]) -> str:
    return (ConditionStage.MERGE if dep in landing else ConditionStage.CLAIM).value


def _next_action(container: Container, node: Node) -> str | None:
    """The step a claim of this node would take, before claimability is asked.

    A landing stopped for an agent is handed over by a merge claim, so a `MERGING` node whose
    landing job waits for one reads `merge`; every other step in progress reads null.
    """
    status = stored_status(node)
    if not isinstance(status, Status):
        return None
    if status == Status.MERGING:
        jobs = container.get(JobRepository).for_node(node.id)
        waiting = any(j.kind == JobKind.MERGE and j.state == JobState.NEEDS_AGENT for j in jobs)
        return Action.MERGE.value if waiting else None
    action = next_action(container.get(SnapshotBuilder).cycle(node))
    return action.value if action is not None else None


@task_app.command("list")
def task_list(
    plan: Annotated[str | None, typer.Option("--plan", help="Filter by plan ID")] = None,
    spec: Annotated[
        str | None,
        typer.Option("--spec", help='Filter by spec ID ("none" for tasks whose plan has no spec)'),
    ] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    render_view: Annotated[
        RenderView | None,
        typer.Option("--render", help="Render every listed task in this view instead of a table"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List tasks, filtered by plan, spec, stored status or derived state."""
    container = _get_container(_get_root(path))
    node_repo = container.get(NodeRepository)
    rows = _list_rows(container, NodeKind.TASK, status, state)
    if plan:
        children = set(node_repo.get_children(plan))
        rows = [r for r in rows if r["id"] in children]
    if spec:
        wanted = None if spec == "none" else spec
        rows = [r for r in rows if _task_spec_id(node_repo, r["id"]) == wanted]
    if render_view is not None:
        renderer = container.get(MarkdownRenderer)
        sys.stdout.write(
            "\n\n---\n\n".join(renderer.render(r["id"], view=render_view) for r in rows) + "\n"
        )
        return
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return

    table = Table(title="Tasks")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("State", style="yellow")
    table.add_column("Priority", justify="right")
    table.add_column("Models")
    for r in rows:
        table.add_row(
            escape(r["id"]),
            escape(r["title"]),
            r["state"],
            str(r["priority"]),
            escape(", ".join(r["acceptable_models"])),
        )
    print(table)


@task_app.command("get")
def task_get(
    task_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    fields: Annotated[
        str | None,
        typer.Option(
            "--fields",
            help="Comma-separated keys to print, dotted selects nested; with --json or --yaml",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one node: its state, next step, dependencies, lease and jobs."""
    if fields is not None and not (json_output or yaml_output):
        _stderr.print("[red]--fields requires --json or --yaml[/red]")
        raise typer.Exit(code=1)
    container = _get_container(_get_root(path))
    node_repo = container.get(NodeRepository)
    task = node_repo.get_node(task_id)
    if not task:
        _stderr.print(f"[red]Task '{task_id}' not found[/red]")
        raise typer.Exit(code=1)
    view = _view(container)
    snapshot = view.snapshot
    with _refusing():
        state = view.display(task)
        superseded_by = view.superseded_by(task_id)
    deps = {d: node_repo.get_node(d) for d in node_repo.get_dependencies(task_id)}
    landing = set(node_repo.landing_dependencies(task_id))
    verifications = node_repo.get_verifications(task_id)
    if json_output or yaml_output:
        lease = container.get(RuntimeRepository).get_lease(task_id)
        merge = node_repo.get_section(task_id, "merge")
        last = node_repo.last_verification_results([task_id])
        is_decision = task.kind == NodeKind.DECISION
        waiting, awaiting = waits_on(snapshot, task)
        doc = _node_row(task, state)
        doc.update(
            {
                "spec_id": _task_spec_id(node_repo, task_id),
                "superseded_by": superseded_by,
                "next_action": _next_action(container, task),
                "frontmatter": task.frontmatter,
                "outcome": task.outcome.value if task.outcome else None,
                "verdict": task.verdict,
                "fix_for": task.fix_for.value if task.fix_for else None,
                "claimed_from": task.claimed_from.value if task.claimed_from else None,
                "review_cycles": task.review_cycles,
                "review_counted": task.review_counted,
                "merge_attempts": task.merge_attempts,
                "step_failures": task.step_failures,
                "investigations": task.investigations,
                "resume_at": task.resume_at.value if task.resume_at else None,
                "fix_disputed": task.fix_disputed,
                "resync": task.resync,
                "branch": task.branch or f"tm/{task_id}",
                "backup": backup_of(task, merge.content if merge else ""),
                "requires": task.requires,
                "merge_order": task.merge_order,
                "merge_chain": [] if is_decision else merge_chain(snapshot, task_id),
                "merges_on": None if is_decision else snapshot.nodes[task_id].top,
                "depends_on": [
                    ({"id": d, "status": n.status.value} if n else {"id": d})
                    | {"stage": _stage(d, landing)}
                    for d, n in deps.items()
                ],
                "blocked_by": [d for d, n in deps.items() if n is None] + waiting,
                "awaiting_decisions": awaiting,
                "wait_cycle": knot_cycle(snapshot, task_id),
                "conditions": [
                    c.model_dump(mode="json", exclude={"node_id"})
                    for c in node_repo.get_conditions(task_id)
                ],
                "declared_files": task.frontmatter.get("declared_files") or [],
                "shared_files": task.frontmatter.get("shared_files") or [],
                "locks": [
                    {"key": str(k.key), "mode": k.mode.value}
                    for k in ([] if is_decision else SnapshotBuilder.lock_set(task_id, snapshot))
                ],
                "lock_domain": None
                if is_decision
                else lock_domain(
                    snapshot,
                    task_id,
                    Action.FIX if task.kind in CONTAINERS else Action.IMPLEMENT,
                ),
                "findings": [
                    f.model_dump(mode="json", exclude={"node_id"})
                    for f in node_repo.get_findings(task_id)
                ],
                "notes": [n.text for n in node_repo.get_notes(task_id)],
                "sections": [s.section_key for s in node_repo.get_all_sections(task_id)],
                "verifications": [
                    {
                        "type": v.verification_type.value,
                        "target_path": v.target_path,
                        "expected_pattern": v.expected_pattern,
                        "tree": v.tree,
                        "count_pattern": v.count_pattern,
                        "min_tests": v.min_tests,
                        "last": (r.last() if (r := last.get((task_id, v.row_key))) else None),
                    }
                    for v in verifications
                ],
                "lease": _lease_doc(task_id, lease, path) if lease else None,
                "jobs": [
                    j.model_dump(mode="json")
                    for j in container.get(JobRepository).for_node(task_id)
                ],
            }
        )
        if fields is not None:
            doc = _pick_fields(doc, fields)
        _emit(doc, yaml_output)
        return
    print(f"[bold cyan]Task:[/] {task.id}")
    print(f"[bold]Title:[/] {escape(task.title)}")
    print(f"[bold]Status:[/] {task.status.value}")
    print(f"[bold]State:[/] {state}")
    if superseded_by:
        print(f"[bold]Superseded by:[/] {superseded_by['id']} ({superseded_by['status']})")
    print(f"[bold]Priority:[/] {task.priority}")
    print(f"[bold]Models:[/] {escape(', '.join(task.acceptable_models))}")
    if deps:
        named = [f"{d} (merge)" if d in landing else d for d in deps]
        print(f"[bold]Depends On:[/] {escape(', '.join(named))}")
    if verifications:
        v_str = ", ".join(f"{v.verification_type.value}:{v.target_path}" for v in verifications)
        print(f"[bold]Verifications:[/] {escape(v_str)}")
    cycle = knot_cycle(snapshot, task_id)
    if cycle:
        print(f"[bold]Wait cycle:[/] {escape(' <- '.join(cycle))}")


def _lease_doc(task_id: str, lease: Lease, path: Path | None) -> dict[str, Any]:
    """The lease with what a claim printed beyond it, so a reader that lost the claim's output
    can rebuild it: the repositories the step touches, each one's base and remote, and the
    merges a review of resolved syncs reads alone."""
    base = lease.model_dump(mode="json", exclude={"task_id"})
    if lease.action is None:
        return base
    claims = _claims(_get_root(path))
    node = claims.node(task_id)
    action = Action(lease.action)
    repos = claims.step_repos(node, action)
    ranges = claims.step_ranges(node, action)
    if ranges:
        repos = [repo for repo in repos if repo in ranges]
    worktrees = claims.step_worktrees(node, action, repos, lease.worktree_path)
    return {
        **base,
        "repos": repos,
        "worktrees": worktrees,
        "sparse": claims.lease_sparse(node, action, repos, worktrees),
        "bases": {r: claims.target_of(task_id, r) for r in repos},
        "remotes": {r: claims.config.remote(r) for r in repos},
        **({"ranges": ranges} if ranges else {}),
    }
