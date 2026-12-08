from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import audit_app
from taskmanager.cli.common import _JSON_OPTION, _YAML_OPTION, _emit, _get_container, _get_root
from taskmanager.db.ledger_repo import LedgerRepository


@audit_app.command("list")
def audit_list(
    target: Annotated[str | None, typer.Option("--target", help="Filter by target ID")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Limit results")] = 50,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print the latest ledger events, newest first."""
    root = _get_root(path)
    container = _get_container(root)
    ledger_repo = container.get(LedgerRepository)
    events = ledger_repo.list_events(target_id=target, limit=limit)
    if json_output or yaml_output:
        _emit([e.model_dump(mode="json") for e in events], yaml_output)
        return

    table = Table(title="Audit Ledger Events")
    table.add_column("ID", justify="right")
    table.add_column("Timestamp")
    table.add_column("Actor", style="cyan")
    table.add_column("Command")
    table.add_column("Target ID", style="magenta")
    for e in events:
        table.add_row(
            str(e.id or "-"),
            str(e.timestamp),
            escape(e.actor_id),
            escape(e.command),
            escape(e.target_id or "-"),
        )
    print(table)
