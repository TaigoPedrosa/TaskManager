from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import plan_app
from taskmanager.cli.common import (
    _JSON_OPTION,
    _MERGE_OPTION,
    _STATE_OPTION,
    _YAML_OPTION,
    _emit,
    _get_container,
    _get_root,
    _list_rows,
    _print_container,
    _print_rows,
    _refusing,
    _text_input,
)
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import DisplayStatus, Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.operations import Operations


@plan_app.command("move")
def plan_move(
    plan_id: str,
    spec: Annotated[str, typer.Option("--spec", help="New parent spec ID")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Re-parent a plan and its tasks under a spec that lands on the same branch."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        ops.move_plan(plan_id, spec)
    print(f"[green]Moved {plan_id} to {spec}[/green]")


@plan_app.command("add")
def plan_add(
    spec: Annotated[str, typer.Option("--spec", help="Parent spec ID")],
    title: Annotated[str | None, typer.Argument(help="The title, or --title-file")] = None,
    title_file: Annotated[
        Path | None, typer.Option("--title-file", help="Read the title from a file")
    ] = None,
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Plan slug")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    review: Annotated[
        bool | None,
        typer.Option("--review/--no-review", help="A review step follows the children"),
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed on this plan")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a plan under a spec."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    text = _text_input(title, title_file, "the title", "--title-file")
    with _refusing():
        plan_id = ops.add_plan(
            text, spec, slug, priority, order, review=review, fix=fix, merge=merge
        )
    print(f"[green]Added plan {plan_id}[/green]")


@plan_app.command("list")
def plan_list(
    spec: Annotated[str | None, typer.Option("--spec", help="Filter by spec ID")] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List plans, optionally those of one spec."""
    container = _get_container(_get_root(path))
    rows = _list_rows(container, NodeKind.PLAN, status, state)
    if spec:
        children = set(container.get(NodeRepository).get_children(spec))
        rows = [r for r in rows if r["id"] in children]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    _print_rows("Plans", rows)


@plan_app.command("get")
def plan_get(
    plan_id: str,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one plan and its tasks."""
    container = _get_container(_get_root(path))
    _print_container("Plan", container, plan_id, "Tasks", json_output, yaml_output)
