import sys
from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import app
from taskmanager.cli.common import _emit, _get_container, _get_root, _user_errors
from taskmanager.core.enums import NodeKind, SearchMode
from taskmanager.core.status import Status
from taskmanager.engine.search import SearchEngine


@app.command("index")
def index_cmd(
    rebuild: Annotated[
        bool, typer.Option("--rebuild", help="Drop the vector table and embed everything again")
    ] = False,
    kind: Annotated[NodeKind | None, typer.Option("--kind", help="task, plan or spec only")] = None,
    show_status: Annotated[
        bool, typer.Option("--status", help="Print provider, size and staleness instead")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Embed each node's title and sections for `tm search`; unchanged text is skipped."""
    root = _get_root(path)
    engine = _get_container(root).get(SearchEngine)
    with _user_errors():
        if show_status:
            for key, value in engine.status().items():
                sys.stdout.write(f"{key}: {value}\n")
            return

        def progress(done: int, total: int) -> None:
            if done % 25 == 0 or done == total:
                sys.stdout.write(f"embedded {done}/{total}\n")

        report = engine.index([kind] if kind else [], rebuild, progress)
    print(
        f"[green]Indexed {report.embedded} items: {report.unchanged} unchanged, "
        f"{report.removed} removed[/green]"
    )


@app.command("search")
def search_cmd(
    query: Annotated[list[str], typer.Argument(help="Words to look for")],
    mode: Annotated[SearchMode, typer.Option("--mode", help="auto, fts, semantic or hybrid")] = (
        SearchMode.AUTO
    ),
    kind: Annotated[NodeKind | None, typer.Option("--kind", help="task, plan or spec")] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    plan: Annotated[str | None, typer.Option("--plan", help="Only this plan and its tasks")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="Most results to print")] = 10,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Find tasks, plans and specs by words (fts), by meaning (semantic) or both (hybrid)."""
    root = _get_root(path)
    engine = _get_container(root).get(SearchEngine)
    with _user_errors():
        hits, used = engine.run(" ".join(query), mode, [kind] if kind else [], status, plan, limit)
        stale = engine.stale_nodes() if used is not SearchMode.FTS else set()
    if stale:
        sys.stderr.write(f"warning: {len(stale)} nodes changed since `tm index`: run it\n")
    if json_output or yaml_output:
        _emit({"mode": used.value, "results": [h.as_dict() for h in hits]}, yaml_output)
        return
    for hit in hits:
        where = f" plan {hit.plan}" if hit.plan and hit.plan != hit.id else ""
        section = f" section {hit.section}" if hit.section else ""
        sys.stdout.write(
            f"{hit.id}  {hit.kind}  {hit.status}{where}{section}  {hit.score}\n"
            f"  {hit.title}\n  {hit.snippet}\n"
        )
    sys.stdout.write(f"{len(hits)} results, mode: {used.value}\n")
