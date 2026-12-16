from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import task_app
from taskmanager.cli.common import _AgentOption, _claims, _get_root, _refusing, _TokenOption


@task_app.command("declare")
def task_declare(
    node_id: str,
    add: Annotated[
        list[str],
        typer.Option("--add", help="A lock key the step now edits, repeatable"),
    ],
    shared: Annotated[
        bool,
        typer.Option("--shared", help="Add the keys shared: new children only, no edit in place"),
    ] = False,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Declare and lock more keys from the implement or fix step holding the node."""
    with _refusing():
        declared = _claims(_get_root(path), agent).declare(
            node_id, add, agent=agent, token=token, shared=shared
        )
    print(f"[green]{node_id} declares: {escape(', '.join(declared))}[/green]")
