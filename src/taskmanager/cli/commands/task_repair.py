from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import task_app
from taskmanager.cli.common import _claims, _get_root, _refusing
from taskmanager.core.status import Outcome, Status


@task_app.command("reopen")
def task_reopen(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why, and what to do differently")],
    new_branch: Annotated[
        bool, typer.Option("--new-branch", help="Rename the old branch to <branch>@<n>")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """From FAILED, DEFERRED or ABANDONED back into the cycle, keeping the branch; a COMPLETED
    spec or plan back to READY for new children, on its own branch, the target merged in."""
    with _refusing():
        status = _claims(_get_root(path)).reopen(node_id, note, new_branch=new_branch)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("reset")
def task_reset(
    node_id: str,
    to: Annotated[
        Status,
        typer.Option("--to", help="READY, IMPLEMENTED, REVIEWED, FIXED, LANDED or COMPLETED"),
    ],
    note: Annotated[str, typer.Option("--note", help="Why the stored state was wrong")],
    outcome: Annotated[
        Outcome | None,
        typer.Option("--outcome", help="For REVIEWED: approve, reject or merge_failed"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A ledgered repair of a node with no live lease or job."""
    with _refusing():
        status = _claims(_get_root(path)).reset(node_id, to, note, outcome=outcome)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("defer")
def task_defer(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why, and until when")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Set a node aside until `tm task reopen` brings it back."""
    with _refusing():
        status = _claims(_get_root(path)).defer(node_id, note)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("abandon")
def task_abandon(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why it is dropped")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Drop a node; `tm task reopen` brings it back."""
    with _refusing():
        status = _claims(_get_root(path)).abandon(node_id, note)
    print(f"[green]{node_id} is {status.value}[/green]")
