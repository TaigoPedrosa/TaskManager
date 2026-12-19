import os
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import spec_app
from taskmanager.cli.common import (
    _JSON_OPTION,
    _STATE_OPTION,
    _YAML_OPTION,
    _close_on_exit,
    _emit,
    _get_container,
    _get_root,
    _list_rows,
    _print_container,
    _print_rows,
    _refusing,
    _stderr,
    _text_input,
)
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import DisplayStatus, Status
from taskmanager.engine.archive import archive_spec, archived_repo, unarchive_spec
from taskmanager.engine.deleted import delete_spec, deletions, undelete_spec
from taskmanager.engine.operations import Operations
from taskmanager.engine.stores import deleted_repo


@spec_app.command("add")
def spec_add(
    title: Annotated[str | None, typer.Argument(help="The title, or --title-file")] = None,
    title_file: Annotated[
        Path | None, typer.Option("--title-file", help="Read the title from a file")
    ] = None,
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Specification slug/id")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority (1-100)")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    review: Annotated[
        bool, typer.Option("--review/--no-review", help="A review step follows the children")
    ] = True,
    fix: Annotated[
        bool, typer.Option("--fix/--no-fix", help="A rejection is fixed on this node")
    ] = True,
    merge_on: Annotated[
        str | None,
        typer.Option(
            "--merge-on",
            metavar="<branch>",
            help="The branch the spec lands on (default: repos.<repo>.default_branch)",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a spec, the top-level node that lands on its own branch."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    text = _text_input(title, title_file, "the title", "--title-file")
    with _refusing():
        spec_id = ops.add_spec(
            text, slug, priority, order, review=review, fix=fix, merge_on=merge_on
        )
    print(f"[green]Added spec {spec_id}[/green]")


@spec_app.command("list")
def spec_list(
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    archived: Annotated[
        bool, typer.Option("--archived", help="List the archived specs instead")
    ] = False,
    deleted: Annotated[
        bool,
        typer.Option("--deleted", help="List the deleted specs: from, when, by whom and why"),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List specs with their derived state."""
    root = _get_root(path)
    if archived and deleted:
        _stderr.print("[red]--archived and --deleted name two stores: pass one[/red]")
        raise typer.Exit(code=1)
    if deleted:
        container = _get_container(root)
        trash = deleted_repo(root)
        _close_on_exit(trash.db.close)
        kept = {r["id"] for r in _list_rows(container, NodeKind.SPEC, status, state, trash)}
        logged = [row for row in deletions(root) if row["id"] in kept]
        _list_deleted(logged, json_output or yaml_output, yaml_output)
        return
    cold = archived_repo(root) if archived else None
    if cold is not None:
        _close_on_exit(cold.db.close)
    rows = _list_rows(_get_container(root), NodeKind.SPEC, status, state, cold)
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    _print_rows("Specifications", rows)


@spec_app.command("archive")
def spec_archive(
    spec_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move a finished spec and its whole subtree and history out of the hot databases."""
    root = _get_root(path)
    _get_container(root)
    with _refusing():
        archive_spec(root, spec_id)
    print(f"[green]Archived spec {escape(spec_id)}[/green]")


@spec_app.command("unarchive")
def spec_unarchive(
    spec_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move an archived spec back into the hot databases."""
    root = _get_root(path)
    _get_container(root)
    with _refusing():
        unarchive_spec(root, spec_id)
    print(f"[green]Unarchived spec {escape(spec_id)}[/green]")


def _list_deleted(rows: list[dict[str, str]], machine: bool, as_yaml: bool) -> None:
    if machine:
        _emit(rows, as_yaml)
        return
    table = Table(title="Deleted specifications")
    for column in ("ID", "Title", "Status", "From", "Deleted at", "By", "Why"):
        table.add_column(column)
    for row in rows:
        table.add_row(*(escape(value) for value in row.values()))
    print(table)


_DeleteBy = Annotated[
    str | None, typer.Option("--by", help="Who moves it; $TM_SESSION when absent")
]


def _mover(by: str | None) -> str:
    writer = by or os.environ.get("TM_SESSION") or None
    if writer is None:
        _stderr.print("[red]name who moves it with --by, or set TM_SESSION[/red]")
        raise typer.Exit(code=1)
    return writer


@spec_app.command("delete")
def spec_delete(
    spec_id: str,
    why: Annotated[str, typer.Option("--why", help="Why the spec is trash")],
    by: _DeleteBy = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move a spec that put nothing on its target, with its subtree and history, into the
    deleted store; its id stays taken."""
    root = _get_root(path)
    writer = _mover(by)
    _get_container(root)
    with _refusing():
        delete_spec(root, spec_id, writer, why)
    print(f"[green]Deleted spec {escape(spec_id)}[/green]")


@spec_app.command("undelete")
def spec_undelete(
    spec_id: str,
    by: _DeleteBy = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move a deleted spec back to the store it was deleted from."""
    root = _get_root(path)
    writer = _mover(by)
    _get_container(root)
    with _refusing():
        undelete_spec(root, spec_id, writer)
    print(f"[green]Undeleted spec {escape(spec_id)}[/green]")


@spec_app.command("get")
def spec_get(
    spec_id: str,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one spec and its plans."""
    container = _get_container(_get_root(path))
    _print_container("Spec", container, spec_id, "Plans", json_output, yaml_output)
