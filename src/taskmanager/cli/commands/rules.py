from pathlib import Path
from typing import Annotated

import typer

from taskmanager.cli.app import app
from taskmanager.cli.common import _get_container, _get_root, _stderr
from taskmanager.core.lockscope import declared_paths
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.rules import matching_rules


@app.command("rules")
def rules_cmd(
    node_id: str,
    directory: Annotated[Path, typer.Option("--dir", help="The directory of rule files")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """The rule files in --dir that apply to a node's declared files, one path per line."""
    if not directory.is_dir():
        _stderr.print(f"[red]'{directory}' is not a directory[/red]")
        raise typer.Exit(code=1)
    repo = _get_container(_get_root(path)).get(NodeRepository)
    if repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    for rule in matching_rules(directory, declared_paths(repo.declared_keys(node_id))):
        typer.echo(rule)
