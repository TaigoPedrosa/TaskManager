import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import task_app
from taskmanager.cli.common import (
    _claims,
    _get_container,
    _get_root,
    _refusing,
    _resolve_task_id,
    _stderr,
)
from taskmanager.db.connection import StateSchemaTooNew
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.command import CommandJobs
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import OperationError

# Far inside any lease's TTL, so a command wrapped in `tm task heartbeat` never outlives its lease.
_BEAT_SECONDS = 60


@task_app.command("heartbeat")
def task_heartbeat(
    node_id: Annotated[
        str | None, typer.Argument(help="Node ID (optional inside its worktree)")
    ] = None,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="After `--`, a command to run while the lease is kept alive; exits with its code"
        ),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            help="Run the command as a job that keeps the lease alive, and print the job's id",
        ),
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Extend the live lease on a node, inside its worktree with no id; with a command after
    `--`, keep extending it until the command exits; with --detach, a job does that and
    `tm job status <job> --wait <s>` reads it."""
    if detach and not command:
        raise typer.BadParameter("--detach runs the command given after `--`")
    root = _get_root(path)
    runtime = _get_container(root).get(RuntimeRepository)
    tid = _resolve_task_id(runtime, node_id)
    claims = _claims(root, agent)
    lease = runtime.get_lease(tid)
    with _refusing():
        if lease is not None:
            claims.own(tid, lease, agent, token)
        alive = claims.heartbeat(tid)
    if not alive or lease is None:
        _stderr.print(f"[red]No live lease on {escape(tid)}[/red]")
        raise typer.Exit(code=1)
    if not command:
        print(f"[green]Heartbeat recorded for {tid}[/green]")
        return
    if detach:
        with _refusing():
            job_id = CommandJobs(root, claims).start(tid, lease, command, Path.cwd())
        sys.stdout.write(f"{job_id}\n")
        return
    proc = subprocess.Popen([*ConfigStore(root).wrapper(), *command])
    while True:
        try:
            raise typer.Exit(code=proc.wait(timeout=_BEAT_SECONDS))
        except subprocess.TimeoutExpired:
            pass
        try:
            current = runtime.get_lease(tid)
            # Pinned to the claim it started under: a successor's lease is never extended.
            if current is not None:
                claims.own(tid, current, agent, lease.token)
            if claims.heartbeat(tid):
                continue
            why = f"No live lease on {tid}"
        except (OperationError, StateSchemaTooNew) as exc:
            why = str(exc)
        proc.terminate()
        proc.wait()
        _stderr.print(f"[red]{escape(why)}: the command was stopped[/red]")
        raise typer.Exit(code=1)
