import json
import re
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import app
from taskmanager.cli.common import (
    _get_container,
    _get_root,
    _record_ledger,
    _refuse_import,
    _RefusingImporter,
)
from taskmanager.core.enums import ImportFormat, LedgerCommand
from taskmanager.engine.shape import cross_plan_edges, file_overlaps, spec_shapes
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.renderers.importers import BulkImporter

_IMPORT_SUFFIXES = {
    ".yaml": ImportFormat.YAML,
    ".yml": ImportFormat.YAML,
    ".md": ImportFormat.MARKDOWN,
}


# The fences are whole lines, so a `---` inside a frontmatter value does not end the block.
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\n(?P<frontmatter>.*?)^---[ \t]*$(?:\n(?P<body>.*))?\Z", re.DOTALL | re.MULTILINE
)


def _parse_import(content: str, format: ImportFormat) -> Any:
    import yaml

    if format == ImportFormat.JSON:
        return json.loads(content)
    if format == ImportFormat.YAML:
        return yaml.safe_load(content)
    match = _FRONTMATTER.match(content)
    if not match:
        raise ValueError("a markdown import needs a `---` frontmatter block")
    if (match["body"] or "").strip():
        raise ValueError(
            "a markdown import reads only the frontmatter block; put the text below it in a "
            "section of the document"
        )
    return yaml.safe_load(match["frontmatter"])


@app.command("import")
def import_cmd(
    format: Annotated[
        ImportFormat | None,
        typer.Option(
            "--format",
            help="json, yaml or markdown (default: from the file's suffix, else json)",
        ),
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="File to import (defaults to stdin)")
    ] = None,
    move: Annotated[
        bool,
        typer.Option(
            "--move", help="Re-parent each unclaimed task or plan listed under another parent"
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run", help="Run every check and print the shape; write nothing, not the ledger"
        ),
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create or update specs, plans, tasks and decisions from one document; all or nothing."""
    import yaml

    root = _get_root(path)
    container = _get_container(root)
    source = str(file) if file else "stdin"
    fmt = (
        format or (_IMPORT_SUFFIXES.get(file.suffix.lower()) if file else None) or ImportFormat.JSON
    )
    try:
        content = file.read_text(encoding="utf-8") if file else sys.stdin.read()
        data = _parse_import(content, fmt)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _refuse_import(source, str(exc))
    importer = _RefusingImporter(container.get(BulkImporter), source)
    imported = importer.import_dict(data, move=move, dry_run=dry_run, strict=True)

    if dry_run:
        print(f"[green]Would import {escape(source)}; nothing written[/green]")
    else:
        targets: list[str | None] = [*imported.created, *imported.updated] or [None]
        for node_id in targets:
            _record_ledger(
                container,
                command=LedgerCommand.IMPORT,
                target_id=node_id,
                payload={"format": fmt.value, "file": source},
            )
        print(f"[green]Imported {escape(source)}[/green]")
    sys.stdout.write(f"created: {', '.join(imported.created) or '-'}\n")
    sys.stdout.write(f"updated: {', '.join(imported.updated) or '-'}\n")
    snapshot = (
        imported.tree if imported.tree is not None else container.get(SnapshotBuilder).build()
    )
    touched = [*imported.created, *imported.updated]
    for shape in spec_shapes(snapshot, touched):
        levels = ", ".join(str(n) for n in shape.ready_per_level)
        sys.stdout.write(f"shape {shape.spec}: depth {shape.depth}; ready per level: {levels}\n")
    for edge in cross_plan_edges(snapshot, touched):
        sys.stdout.write(
            f"crosses plans: {edge.owner} waits on all of {edge.plan} through {edge.through}\n"
        )
    try:
        for line in file_overlaps(snapshot, touched):
            sys.stdout.write(f"{line}\n")
    except Exception as exc:  # noqa: BLE001 -- the import has committed; a report must not fail it
        sys.stdout.write(f"overlaps not computed: {exc}\n")
