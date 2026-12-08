from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import task_app
from taskmanager.cli.common import _claims, _csv, _get_root, _refusing


@task_app.command("complete")
def task_complete(
    node_id: str,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    superseded_by: Annotated[
        str | None,
        typer.Option(
            "--superseded-by",
            help="Ends an investigation by splitting the node: comma-separated replacement IDs",
        ),
    ] = None,
    unchanged: Annotated[
        str | None,
        typer.Option(
            "--unchanged",
            help="Ends an investigation that changed nothing, handing the node to its owner "
            "with this cause",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Close an implement, a fix or an investigate step."""
    with _refusing():
        status = _claims(_get_root(path), agent).complete(
            node_id,
            agent=agent,
            token=token,
            superseded_by=_csv(superseded_by),
            unchanged=unchanged,
        )
    print(f"[green]{node_id} is {status.value}[/green]")
