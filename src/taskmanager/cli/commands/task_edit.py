import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import condition_app, task_app
from taskmanager.cli.common import (
    _MERGE_OPTION,
    _claims,
    _csv,
    _get_container,
    _get_root,
    _refusing,
    _text_input,
    _TokenOption,
)
from taskmanager.core.enums import TransferMode
from taskmanager.core.models import Node
from taskmanager.core.status import ConditionStage
from taskmanager.engine.operations import Operations

_SET_OPTION = typer.Option(
    "--set",
    help="Frontmatter key=value, repeatable; the value is JSON when it parses "
    '(declared_files=\'["a","b"]\'), else text',
)


_ADD_FIELD_OPTIONS: dict[str, str] = {
    "target_repo": "--repo",
    "title": "the TITLE argument",
    "priority": "--priority",
    "ordinal": "--order",
    "acceptable_models": "--models",
    "review": "--review/--no-review",
    "fix": "--fix/--no-fix",
    "merge": "--merge",
    "requires": "--requires",
}


_UPDATE_FIELD_OPTIONS: dict[str, str] = {
    "target_repo": "--repo",
    "title": "--title",
    "priority": "--priority",
    "acceptable_models": "--models",
    "review": "--review/--no-review",
    "fix": "--fix/--no-fix",
    "merge": "--merge",
    "requires": "--requires",
    "merge_order": "--merge-order",
}


def _frontmatter_pairs(pairs: list[str] | None, options: dict[str, str]) -> dict[str, Any]:
    frontmatter: dict[str, Any] = {}
    for pair in pairs or []:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"--set takes key=value, got '{pair}'")
        if key in Node.model_fields:
            # A frontmatter key named like a field is stored beside the field and never read.
            if key in options:
                how = f"set it with {options[key]}"
            elif key in _ADD_FIELD_OPTIONS or key in _UPDATE_FIELD_OPTIONS:
                how = "this command has no option for it"
            else:
                how = "tm sets it"
            raise typer.BadParameter(f"{key} is a node field, not frontmatter: {how}")
        try:
            frontmatter[key] = json.loads(raw)
        except ValueError:
            frontmatter[key] = raw
    return frontmatter


@task_app.command("add")
def task_add(
    plan: Annotated[str, typer.Option("--plan", help="Parent plan ID")],
    title: Annotated[str | None, typer.Argument(help="The title, or --title-file")] = None,
    title_file: Annotated[
        Path | None, typer.Option("--title-file", help="Read the title from a file")
    ] = None,
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Task slug")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    depends_on: Annotated[
        str | None, typer.Option("--depends-on", help="Comma-separated dependency IDs")
    ] = None,
    models: Annotated[
        str | None, typer.Option("--models", help="Comma-separated acceptable models")
    ] = None,
    review: Annotated[
        bool | None,
        typer.Option("--review/--no-review", help="A review step follows implement"),
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed by this task")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    requires: Annotated[
        str | None, typer.Option("--requires", help="Comma-separated agent capabilities")
    ] = None,
    repo: Annotated[str | None, typer.Option("--repo", help="Target repository directory")] = None,
    set_frontmatter: Annotated[list[str] | None, _SET_OPTION] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a task under a plan."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    frontmatter = _frontmatter_pairs(set_frontmatter, _ADD_FIELD_OPTIONS)
    text = _text_input(title, title_file, "the title", "--title-file")
    with _refusing():
        task_id = ops.add_task(
            text,
            plan,
            slug,
            priority,
            order,
            _csv(depends_on),
            _csv(models),
            review=review,
            fix=fix,
            merge=merge,
            requires=_csv(requires),
            frontmatter=frontmatter,
            repo=repo,
        )
    print(f"[green]Added task {task_id}[/green]")


@task_app.command("supersede")
def task_supersede(
    old_id: str,
    new_id: str,
    transfer_blocks: Annotated[
        str,
        typer.Option(
            "--transfer-blocks", help="Transfer blocks: all, none, or comma-separated task IDs"
        ),
    ] = TransferMode.ALL.value,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Replace a task with another; the old one's dependents move to the new one."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.supersede(old_id, new_id, transfer_blocks)
    print(f"[green]Task {old_id} superseded by {new_id}[/green]")


@task_app.command("depends")
def task_depends(
    task_id: str,
    add: Annotated[
        str | None,
        typer.Option(
            "--add",
            help=(
                "Comma-separated ids this node now depends on; an edge is satisfied once the "
                "dependency's code lands where this node builds"
            ),
        ),
    ] = None,
    remove: Annotated[
        str | None, typer.Option("--remove", help="Comma-separated ids to stop depending on")
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Add or remove dependency edges; nothing is written if any is refused."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)

    def ids(raw: str | None) -> list[str]:
        return [x.strip() for x in (raw or "").split(",") if x.strip()]

    to_add, to_remove = ids(add), ids(remove)
    if not to_add and not to_remove:
        raise typer.BadParameter("give --add and/or --remove")
    gated = [x for x in to_add if ":" in x]
    if gated:
        raise typer.BadParameter(
            f"{', '.join(gated)}: a dependency is a bare id; an edge waits for the "
            "dependency's code to land, so it carries no status gate"
        )
    with _refusing():
        deps = ops.set_dependencies(task_id, to_add, to_remove)
    print(f"[green]{task_id} depends on: {escape(', '.join(deps)) or '-'}[/green]")


@task_app.command("update")
def task_update(
    task_id: str,
    title: Annotated[str | None, typer.Option("--title")] = None,
    priority: Annotated[int | None, typer.Option("--priority", "-p")] = None,
    models: Annotated[
        str | None, typer.Option("--models", help="Comma-separated acceptable models")
    ] = None,
    repo: Annotated[str | None, typer.Option("--repo", help="Target repository directory")] = None,
    set_frontmatter: Annotated[list[str] | None, _SET_OPTION] = None,
    unset_frontmatter: Annotated[
        list[str] | None,
        typer.Option("--unset", help="Frontmatter key to remove, repeatable"),
    ] = None,
    review: Annotated[
        bool | None, typer.Option("--review/--no-review", help="A review step follows implement")
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed by this node")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    requires: Annotated[
        str | None,
        typer.Option("--requires", help="Comma-separated agent capabilities; '' clears them"),
    ] = None,
    merge_order: Annotated[
        str | None,
        typer.Option("--merge-order", help="Comma-separated repositories, for a plan or a spec"),
    ] = None,
    new_branch: Annotated[
        bool,
        typer.Option(
            "--new-branch",
            help="Set aside as <branch>@<n> each branch cut from a landing target this moves "
            "off, so the next claim cuts it from the new one",
        ),
    ] = False,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Change a node's title, priority, models, repository, flags or frontmatter."""
    root = _get_root(path)
    frontmatter_set = _frontmatter_pairs(set_frontmatter, _UPDATE_FIELD_OPTIONS)
    with _refusing():
        update = (
            _claims(root).update_on_new_branch
            if new_branch
            else _get_container(root).get(Operations).update_node
        )
        changed = update(
            task_id,
            title=title,
            priority=priority,
            models=_csv(models) if models is not None else None,
            repo=repo,
            frontmatter_set=frontmatter_set or None,
            frontmatter_unset=unset_frontmatter,
            review=review,
            fix=fix,
            merge=merge,
            requires=_csv(requires) if requires is not None else None,
            merge_order=_csv(merge_order) if merge_order is not None else None,
            token=token,
        )
    print(f"[green]Updated {task_id}: {', '.join(changed)}[/green]")


@task_app.command("move")
def task_move(
    task_id: str,
    plan: Annotated[str, typer.Option("--plan", help="New parent plan ID")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Re-parent a task: drop its old plan's `contains` edge and add the new one."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.move_task(task_id, plan)
    print(f"[green]Moved {task_id} to {plan}[/green]")


@condition_app.command("add")
def condition_add(
    node_id: str,
    needs: Annotated[str, typer.Option("--needs", help="The state outside the corpus")],
    command: Annotated[str, typer.Option("--command", help="Exits 0 once the state holds")],
    stage: Annotated[
        ConditionStage, typer.Option("--stage", help="claim or merge")
    ] = ConditionStage.CLAIM,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Make a node wait until a command exits 0."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        added = ops.add_condition(node_id, needs, command, stage)
    print(f"[green]Added condition {added.idx} to {node_id}[/green]")


@condition_app.command("remove")
def condition_remove(
    node_id: str,
    idx: int,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove a condition by its index."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        ops.remove_condition(node_id, idx)
    print(f"[green]Removed condition {idx} from {node_id}[/green]")
