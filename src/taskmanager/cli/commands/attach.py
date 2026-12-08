from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import app
from taskmanager.cli.common import _emit, _get_container, _get_root, _refusing
from taskmanager.engine.operations import Operations


@app.command("attach")
def attach_cmd(
    node_id: str,
    file: Path,
    caption: Annotated[str, typer.Option("--caption")] = "",
    source: Annotated[str | None, typer.Option("--source")] = None,
    replace: Annotated[
        str | None, typer.Option("--replace", help="Asset name to re-capture")
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Copy a file into the estate as an asset of a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        entry = ops.attach(node_id, file, caption, source, replace)
    print(f"[green]Attached {entry['asset']} to {node_id}[/green]")


@app.command("detach")
def detach_cmd(
    node_id: str,
    asset: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove an asset from a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.detach(node_id, asset)
    print(f"[green]Detached {asset} from {node_id}[/green]")


@app.command("attachments")
def attachments_cmd(
    node_id: str,
    check: Annotated[bool, typer.Option("--check", help="Re-hash project-file sources")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List a node's assets; --check re-hashes the ones copied from project files."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        entries = ops.list_attachments(node_id, check)
    if json_output or yaml_output:
        _emit(entries, yaml_output)
        return
    table = Table(title=f"Attachments of {escape(node_id)}")
    for column in ("Asset", "Name", "Caption", "Source", "State"):
        table.add_column(column)
    for e in entries:
        source = e.get("source") or {}
        table.add_row(
            escape(str(e.get("asset"))),
            escape(str(e.get("name"))),
            escape(str(e.get("caption") or "")),
            escape(str(source.get("uri") or "-")),
            escape(str(source.get("state") or "-")),
        )
    print(table)
