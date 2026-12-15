from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.table import Table
from rich.text import Text

from taskmanager.cli.app import run_app
from taskmanager.cli.common import (
    _archive_due,
    _claims,
    _emit,
    _get_container,
    _get_root,
    _print_jobs,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.claims import LIVE_JOBS


@run_app.command("list")
def run_list(
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Every live lease, locked file and running or stopped job."""
    container = _get_container(_get_root(path))
    runtime_repo = container.get(RuntimeRepository)
    leases = runtime_repo.list_leases()
    locks = runtime_repo.list_locks()
    jobs = container.get(JobRepository).list_jobs(states=LIVE_JOBS)
    if json_output or yaml_output:
        _emit(
            {
                "leases": [lease.model_dump(mode="json") for lease in leases],
                "locks": [lock.model_dump(mode="json") for lock in locks],
                "jobs": [job.model_dump(mode="json") for job in jobs],
            },
            yaml_output,
        )
        return

    table_leases = Table(title="Active Leases")
    for column in ("Node ID", "Action", "Agent ID", "Session ID", "Worktree", "Last Heartbeat"):
        table_leases.add_column(column)
    for lease in leases:
        table_leases.add_row(
            lease.task_id,
            lease.action.value if lease.action else "-",
            lease.agent_id,
            lease.session_id,
            lease.worktree_path or "-",
            lease.last_heartbeat.isoformat(),
        )
    print(table_leases)

    table_locks = Table(title="Locked Files")
    table_locks.add_column("Domain")
    table_locks.add_column("File Path", style="green")
    table_locks.add_column("Scope")
    table_locks.add_column("Node ID", style="cyan")
    table_locks.add_column("Mode")
    for lock in locks:
        table_locks.add_row(
            lock.domain,
            Text(lock.file_path),
            # A heading may hold `[...]`, which a plain string would read as markup.
            Text(lock.scope),
            lock.task_id,
            lock.lock_type.value,
        )
    print(table_locks)
    _print_jobs("Live Jobs", jobs)


@run_app.command("sweep")
def run_sweep(
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Return every step whose lease expired to the status it was claimed from."""
    root = _get_root(path)
    _get_container(root)
    _archive_due(root)
    swept = _claims(root).sweep()
    if swept:
        print(f"[yellow]Swept {len(swept)} expired lease(s): {', '.join(swept)}[/yellow]")
    else:
        print("[green]No expired leases found.[/green]")
