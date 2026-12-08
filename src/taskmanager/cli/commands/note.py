from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import note_app
from taskmanager.cli.common import (
    _AgentOption,
    _claims,
    _emit,
    _get_container,
    _get_root,
    _refusing,
    _stderr,
    _TokenOption,
)
from taskmanager.db.node_repo import NodeRepository


@note_app.command("add")
def note_add(
    node_id: str,
    text: str,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Leave one line on the node from the implement, fix, investigate, merge or sync step holding it."""
    with _refusing():
        added = _claims(_get_root(path), agent).add_note(node_id, text, agent=agent, token=token)
    print(added.number)


@note_app.command("list")
def note_list(
    node_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A node's notes, oldest first."""
    node_repo = _get_container(_get_root(path)).get(NodeRepository)
    if node_repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    notes = node_repo.get_notes(node_id)
    if json_output or yaml_output:
        _emit([n.model_dump(mode="json", exclude={"node_id"}) for n in notes], yaml_output)
        return
    for n in notes:
        print(f"{n.number}. {escape(n.text)}")
