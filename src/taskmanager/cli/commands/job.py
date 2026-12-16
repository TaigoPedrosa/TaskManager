import sys
import time
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import job_app, merge_app
from taskmanager.cli.common import (
    _JSON_OPTION,
    _YAML_OPTION,
    _close_on_exit,
    _emit,
    _get_container,
    _get_root,
    _pick_fields,
    _print_jobs,
    _refuse_pre_lifecycle,
    _refusing,
    _stderr,
)
from taskmanager.core.status import JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.engine.merge import MergeJobs


def _merge_jobs(root: Path, agent: str | None = None) -> MergeJobs:
    _refuse_pre_lifecycle(root)
    landing = MergeJobs.open(root, actor=agent)
    _close_on_exit(landing.claims.close)
    return landing


@job_app.command("status")
def job_status(
    job_id: str,
    wait: Annotated[
        int,
        typer.Option("--wait", min=0, help="Block up to this many seconds while the job runs"),
    ] = 0,
    fields: Annotated[
        str | None,
        typer.Option("--fields", help="Comma-separated keys to print; dotted selects nested"),
    ] = None,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a job; with --wait, once it leaves `running` or the time is up."""
    jobs = _get_container(_get_root(path)).get(JobRepository)
    deadline = time.monotonic() + wait
    job = jobs.get(job_id)
    while job is not None and job.state == JobState.RUNNING:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(1.0, left))
        job = jobs.get(job_id)
    if job is None:
        _stderr.print(f"[red]No job '{escape(job_id)}'[/red]")
        raise typer.Exit(code=1)
    doc = job.model_dump(mode="json")
    if fields is not None:
        doc = _pick_fields(doc, fields)
    _emit(doc, yaml_output)


@job_app.command("list")
def job_list(
    node: Annotated[str | None, typer.Option("--node", help="Only this node's jobs")] = None,
    state: Annotated[
        list[JobState] | None, typer.Option("--state", help="Only jobs in this state, repeatable")
    ] = None,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Landing, sync and command jobs, oldest first."""
    jobs = _get_container(_get_root(path)).get(JobRepository).list_jobs(node, state or None)
    if json_output or yaml_output:
        _emit([job.model_dump(mode="json") for job in jobs], yaml_output)
        return
    _print_jobs("Jobs", jobs)


@job_app.command("log")
def job_log(
    job_id: str,
    run: Annotated[
        Literal["tip", "base", "verify"] | None,
        typer.Option("--run", help="Only this gate or verify run, headed with its commit"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a job's log, or one gate or verify run of a landing's, in full."""
    landing = _merge_jobs(_get_root(path))
    with _refusing():
        text = landing.read_log(job_id, run)
    sys.stdout.write(text)


def _failing_ids(value: str | None) -> frozenset[str] | None:
    """Test ids as a comma or newline list, or read from the file `@path` names."""
    if value is None:
        return None
    text = value
    if value.startswith("@"):
        try:
            text = Path(value[1:]).read_text(encoding="utf-8")
        except OSError as err:
            raise typer.BadParameter(f"cannot read {value[1:]}: {err.strerror}") from err
    return frozenset(i.strip() for i in text.replace(",", "\n").splitlines() if i.strip())


@job_app.command("resume")
def job_resume(
    job_id: str,
    own_defect: Annotated[
        str | None, typer.Option("--own-defect", help="The node's own defect, as a finding")
    ] = None,
    push: Annotated[
        bool,
        typer.Option(
            "--push", help="Move the target past a red gate the evidence attributes to the target"
        ),
    ] = False,
    tip_failing: Annotated[
        str | None,
        typer.Option("--tip-failing", help="With --push: the merge run's failing ids, or @file"),
    ] = None,
    base_failing: Annotated[
        str | None,
        typer.Option("--base-failing", help="With --push: the target run's failing ids, or @file"),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """How an agent finishes a merge or sync job that stopped for it."""
    if own_defect is not None and push:
        raise typer.BadParameter("--own-defect and --push contradict each other")
    if not push and (tip_failing is not None or base_failing is not None):
        raise typer.BadParameter("--tip-failing and --base-failing go with --push")
    landing = _merge_jobs(_get_root(path), agent)
    with _refusing():
        state = landing.resume(
            job_id,
            own_defect=own_defect,
            push=push,
            agent=agent,
            token=token,
            tip_failing=_failing_ids(tip_failing),
            base_failing=_failing_ids(base_failing),
        )
    print(f"[green]Job {job_id}: {state.value}[/green]")


@merge_app.command("start")
def merge_start(
    node_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Start the merge of a node a merge claim holds, as a detached job, and print its id."""
    landing = _merge_jobs(_get_root(path))
    with _refusing():
        job_id = landing.start_merge(node_id)
    sys.stdout.write(f"{job_id}\n")
