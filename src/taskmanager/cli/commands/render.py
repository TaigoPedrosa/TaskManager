import sys
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import app
from taskmanager.cli.common import (
    _archive_due,
    _close_on_exit,
    _emit,
    _get_container,
    _get_root,
    _stderr,
)
from taskmanager.core.enums import RecommendationStrategy, RenderView
from taskmanager.core.naming import QualifiedPath
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine.archive import archived_repo
from taskmanager.engine.heuristics import RecommendationEngine
from taskmanager.engine.stores import deleted_repo
from taskmanager.renderers.markdown import MarkdownRenderer


@app.command("next")
def next_tasks(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of tasks")] = 5,
    strategy: Annotated[
        RecommendationStrategy, typer.Option("--strategy", help="Scoring strategy")
    ] = RecommendationStrategy.BALANCED,
    plan: Annotated[str | None, typer.Option("--plan", help="Filter by plan ID")] = None,
    spec: Annotated[
        str | None,
        typer.Option("--spec", help='Filter by spec ID ("none" for tasks whose plan has no spec)'),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Filter by acceptable model")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """What can be worked on now, scored. The owner's own queue is `tm decision list --status open`,
    not this command: an open decision blocks its task out of `next` until it is answered."""
    root = _get_root(path)
    container = _get_container(root)
    _archive_due(root)
    heuristics = container.get(RecommendationEngine)

    ranked = heuristics.get_next_tasks(
        plan_id=plan, spec_id=spec, model_filter=model, strategy=strategy, limit=limit
    )

    if json_output or yaml_output:
        data = [
            {
                "task_id": t.task_id,
                "title": t.title,
                "plan_id": t.plan_id,
                "score": t.score,
                "priority": t.priority,
                "acceptable_models": t.acceptable_models,
                "unblocking_count": t.unblocking_count,
                "declared_files": t.declared_files,
                "shared_files": t.shared_files,
                "locks": [{"key": str(k.key), "mode": k.mode.value} for k in t.locks],
                "lock_domain": t.lock_domain,
            }
            for t in ranked
        ]
        _emit(data, yaml_output)
        return

    table = Table(title="Recommended Next Tasks")
    table.add_column("Task ID", style="cyan", no_wrap=True)
    table.add_column("Title")
    table.add_column("Plan", style="magenta", no_wrap=True)
    table.add_column("Score", justify="right", style="green")
    table.add_column("Priority", justify="right")
    table.add_column("Models")
    for t in ranked:
        table.add_row(
            escape(t.task_id),
            escape(t.title),
            escape(t.plan_id or "-"),
            f"{t.score:.2f}",
            str(t.priority),
            ", ".join(t.acceptable_models),
        )
    print(table)


@app.command("render")
def render(
    qualified_ids: Annotated[
        list[str], typer.Argument(help="Qualified node path(s) (e.g. AUTH-USER-LOGIN)")
    ],
    view: Annotated[
        RenderView, typer.Option("--view", "-v", help="View projection: summary, subagent, or full")
    ] = RenderView.FULL,
    recursive: Annotated[
        bool,
        typer.Option(
            "--recursive",
            "-r",
            help="Also render every child, depth-first (a spec's plans and their tasks)",
        ),
    ] = False,
    archived: Annotated[
        bool, typer.Option("--archived", help="Render from the archived specs")
    ] = False,
    deleted: Annotated[
        bool, typer.Option("--deleted", help="Render from the deleted specs")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print nodes as markdown: full, summary, or the subagent brief."""
    root = _get_root(path)
    container = _get_container(root)
    if archived and deleted:
        _stderr.print("[red]--archived and --deleted name two stores: pass one[/red]")
        raise typer.Exit(code=1)
    if archived or deleted:
        stored = archived_repo(root) if archived else deleted_repo(root)
        _close_on_exit(stored.db.close)
        renderer = MarkdownRenderer(stored, JobRepository(stored.db))
    else:
        renderer = container.get(MarkdownRenderer)
    outputs = []
    for qualified_id in qualified_ids:
        qp = QualifiedPath.parse(qualified_id)
        if recursive and qp.section_key:
            _stderr.print(
                "[red]--recursive renders a node, not one of its sections; "
                "drop the `:section` part[/red]"
            )
            raise typer.Exit(code=1)
        try:
            outputs.append(
                renderer.render_recursive(qp.node_id, view=view)
                if recursive
                else renderer.render(qp.node_id, view=view)
            )
        except ValueError as exc:
            _stderr.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=1) from exc
    sys.stdout.write("\n\n---\n\n".join(outputs) + "\n")
