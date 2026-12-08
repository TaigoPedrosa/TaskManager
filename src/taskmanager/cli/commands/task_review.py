from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import task_app
from taskmanager.cli.common import _claims, _get_root, _refusing


@task_app.command("review")
def task_review(
    node_id: str,
    approve: Annotated[bool, typer.Option("--approve")] = False,
    reject: Annotated[bool, typer.Option("--reject")] = False,
    clean: Annotated[
        bool, typer.Option("--clean", help="Nothing was found: no finding was recorded")
    ] = False,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Close a review step over the findings recorded since the claim, or --clean. Without --approve
    or --reject the verdict is the open blocking findings: reject while one is open."""
    if approve and reject:
        raise typer.BadParameter("give at most one of --approve or --reject")
    verdict = True if approve else False if reject else None
    with _refusing():
        status = _claims(_get_root(path), agent).review(
            node_id, verdict, clean, agent=agent, token=token
        )
    print(f"[green]{node_id} is {status.value}[/green]")
