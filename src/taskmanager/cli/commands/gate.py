import sys
from pathlib import Path
from typing import Annotated

import typer

from taskmanager.cli.app import gate_app
from taskmanager.cli.common import (
    _close_on_exit,
    _get_root,
    _refuse_pre_lifecycle,
    _refusing,
    _stderr,
)
from taskmanager.engine.merge import MergeJobs


@gate_app.command("run")
def gate_run(
    repo: str,
    spec: Annotated[str, typer.Option("--spec", help="The spec whose landing the run stands for")],
    ref: Annotated[
        str | None,
        typer.Option("--ref", help="Run at this ref; the head of the spec's target by default"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Run a repository's main gate on a spec's target and keep the run as its baseline."""
    root = _get_root(path)
    _refuse_pre_lifecycle(root)
    landing = MergeJobs.open(root)
    _close_on_exit(landing.claims.close)
    with _refusing():
        run, sha = landing.prove(spec, repo, ref)
    ran = "unknown" if run.tests_ran is None else str(run.tests_ran)
    sys.stdout.write(
        f"commit: {sha}\nexit code: {run.exit_code}\ntests ran: {ran}\n"
        f"failing: {', '.join(sorted(run.failing or ())) or 'none'}\n"
    )
    if run.timed_out or run.tests_ran == 0:
        _stderr.print(f"[red]the run proves nothing: {run.no_tests or 'it timed out'}[/red]")
        raise typer.Exit(code=1)
