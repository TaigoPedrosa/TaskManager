import sys
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import section_app
from taskmanager.cli.common import (
    _AgentOption,
    _get_container,
    _get_root,
    _refusing,
    _stderr,
    _TokenOption,
)
from taskmanager.core.naming import QualifiedPath
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.operations import Operations


@section_app.command("get")
def section_get(
    qualified_path: str,
    key: Annotated[str | None, typer.Argument(help="Section key, instead of <id>:<key>")] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one section of a node, or all of them; the header goes to stderr."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    qp = QualifiedPath.parse(qualified_path)
    if key is not None:
        if qp.section_key:
            raise typer.BadParameter("give the key as <id>:<key> or as its own argument, not both")
        qp = QualifiedPath.parse(f"{qp.node_id}:{key}")
    if node_repo.get_node(qp.node_id) is None:
        _stderr.print(f"[red]Node '{escape(qp.node_id)}' not found[/red]")
        raise typer.Exit(code=1)

    if not qp.section_key:
        secs = node_repo.get_all_sections(qp.node_id)
        if not secs:
            print(f"[yellow]No sections found for node '{escape(qp.node_id)}'[/yellow]")
            return
        for s in secs:
            sys.stdout.write(f"{s.header}\n{s.content}\n\n")
        return

    sec = node_repo.get_section(qp.node_id, qp.section_key)
    if not sec:
        _stderr.print(f"[red]Section '{qp.section_key}' not found on node '{qp.node_id}'[/red]")
        raise typer.Exit(code=1)
    # Header on stderr, content alone on stdout, no added newline: `tm section get id:key > f`
    # then `tm section set id:key -f f` round-trips byte-identical.
    if sec.header:
        sys.stderr.write(f"{sec.header}\n")
    sys.stdout.write(sec.content)


@section_app.command("set")
def section_set(
    qualified_path: str,
    content: Annotated[str | None, typer.Argument(help="Section content")] = None,
    content_opt: Annotated[
        str | None, typer.Option("--content", help="Section content text")
    ] = None,
    file: Annotated[
        typer.FileText | None,
        typer.Option("--file", "-f", encoding="utf-8", help="Read content from file, - for stdin"),
    ] = None,
    header: Annotated[str | None, typer.Option("--header", help="Section markdown header")] = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write a section of a node from an argument, --content or --file."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    qp = QualifiedPath.parse(qualified_path)

    if not qp.section_key:
        _stderr.print(
            f"[red]Qualified path must include section key (e.g. {qp.node_id}:steps)[/red]"
        )
        raise typer.Exit(code=1)

    if file:
        text_content = file.read()
    elif content_opt is not None:
        text_content = content_opt
    elif content is not None:
        text_content = content
    else:
        _stderr.print("[red]Give the content as an argument, --content or --file[/red]")
        raise typer.Exit(code=1)

    # Without --header the stored one stays, so `section get | section set --file -` round-trips.
    stored = container.get(NodeRepository).get_section(qp.node_id, qp.section_key)
    with _refusing():
        ops.set_section(
            qp.node_id,
            qp.section_key,
            text_content,
            header or (stored.header if stored else None),
            token,
        )
    print(f"[green]Saved section {qualified_path}[/green]")


@section_app.command("append")
def section_append(
    qualified_path: str,
    content: Annotated[str | None, typer.Argument(help="Entry text")] = None,
    content_opt: Annotated[str | None, typer.Option("--content", help="Entry text")] = None,
    file: Annotated[
        typer.FileText | None,
        typer.Option(
            "--file", "-f", encoding="utf-8", help="Read the entry from file, - for stdin"
        ),
    ] = None,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Add one timestamped entry to a section, keeping the entries already there."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    qp = QualifiedPath.parse(qualified_path)
    if not qp.section_key:
        _stderr.print(
            f"[red]Qualified path must include section key (e.g. {qp.node_id}:merge)[/red]"
        )
        raise typer.Exit(code=1)
    text = next(
        (t for t in (file.read() if file else None, content_opt, content) if t is not None), None
    )
    if text is None or not text.strip():
        _stderr.print("[red]Give the entry as an argument, --content or --file[/red]")
        raise typer.Exit(code=1)
    with _refusing():
        ops.append_leased_entry(qp.node_id, qp.section_key, text.strip(), token, agent)
    print(f"[green]Appended to section {qualified_path}[/green]")


@section_app.command("remove")
def section_remove(
    qualified_path: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Delete a section from a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    qp = QualifiedPath.parse(qualified_path)

    if not qp.section_key:
        _stderr.print(
            f"[red]Qualified path must include section key (e.g. {qp.node_id}:steps)[/red]"
        )
        raise typer.Exit(code=1)
    with _refusing():
        ops.remove_section(qp.node_id, qp.section_key)
    print(f"[green]Removed section {qualified_path}[/green]")
