import io
import json
import os
import subprocess
import sys
import time
import traceback
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from taskmanager.cli.app import task_app
from taskmanager.cli.common import (
    _claims,
    _emit,
    _get_root,
    _known_harness,
    _pid_alive,
    _process_start,
    _refusing,
    _stderr,
)
from taskmanager.core.status import Action
from taskmanager.engine.decisions.model import answered_decisions_of

# `tm task start-result` exits with the claim's own code once its result is written; these two
# are its own, apart from the 0, 1 and 3 a claim exits with.
START_RUNNING = 4
START_DEAD = 5


def _starts_dir(root: Path) -> Path:
    return root / ".taskmanager" / "starts"


def _runs(record: dict[str, Any]) -> bool:
    """Whether the process a pid file names still runs. A zombie has exited, and a start tick that
    differs means the pid went to another process."""
    pid = record["pid"]
    if not _pid_alive(pid):
        return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        # No /proc: kill(pid, 0) was the whole answer.
        return True
    return fields[0] != "Z" and fields[19] == record["started"]


def _write_result(result: Path, code: int, stdout: str, stderr: str) -> None:
    """The file appears whole or not at all, so a reader never parses half a result."""
    scratch = result.with_suffix(".tmp")
    scratch.write_text(json.dumps({"exit": code, "stdout": stdout, "stderr": stderr}))
    os.replace(scratch, result)


def _detach(root: Path, node_id: str, agent: str, session: str, options: list[str]) -> None:
    starts = _starts_dir(root)
    starts.mkdir(parents=True, exist_ok=True)
    result = starts / f"{uuid.uuid4().hex}.json"
    proc = subprocess.Popen(
        [sys.executable, "-m", "taskmanager.cli.main", "task", "start", node_id]
        + ["--agent", agent, "--session", session, "--result-file", str(result), "-C", str(root)]
        + options,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    result.with_suffix(".pid").write_text(
        json.dumps({"pid": proc.pid, "started": _process_start(proc.pid)})
    )
    sys.stdout.write(f"{result}\n")


@task_app.command("start")
def task_start(
    node_id: str,
    agent: Annotated[str, typer.Option("--agent", help="Agent identifier")],
    session: Annotated[str, typer.Option("--session", help="Dispatching session identifier")],
    ttl: Annotated[
        int | None, typer.Option("--ttl", min=1, help="Lease seconds (default: lease_ttl.<action>)")
    ] = None,
    worktree_dir: Annotated[
        Path | None,
        typer.Option(
            "--worktree-dir",
            help="Where an implement or fix step cuts its worktree (default: config worktree_dir)",
        ),
    ] = None,
    harness: Annotated[
        str | None,
        typer.Option("--harness", help="The harness that runs the step (default: config harness)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML (default)")] = False,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            help="Run the claim in a process of its own and print the file its result lands in",
        ),
    ] = False,
    result_file: Annotated[
        Path | None,
        typer.Option("--result-file", hidden=True, help="Where a detached claim writes"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Claim the node's next step and print it; `blocked` exits 3 and writes nothing."""
    root = _get_root(path)
    if detach:
        flags = {"--json": json_output, "--yaml": yaml_output}
        valued = {"--ttl": ttl, "--worktree-dir": worktree_dir, "--harness": harness}
        options = [flag for flag, on in flags.items() if on] + [
            part
            for flag, value in valued.items()
            if value is not None
            for part in (flag, str(value))
        ]
        _detach(root, node_id, agent, session, options)
        return
    if result_file is None:
        _claim(root, node_id, agent, session, ttl, worktree_dir, harness, json_output, yaml_output)
        return
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            _claim(
                root, node_id, agent, session, ttl, worktree_dir, harness, json_output, yaml_output
            )
        except typer.Exit as exc:
            code = exc.exit_code
        except Exception:  # noqa: BLE001
            # The result file is the only place its caller can read why the claim failed.
            traceback.print_exc()
            code = 1
    _write_result(result_file, code, out.getvalue(), err.getvalue())


def _claim(
    root: Path,
    node_id: str,
    agent: str,
    session: str,
    ttl: int | None,
    worktree_dir: Path | None,
    harness: str | None,
    json_output: bool,
    yaml_output: bool,
) -> None:
    claims = _claims(root, agent)
    with _refusing():
        _known_harness(claims, harness)
        result = claims.start(
            node_id, agent, session, ttl, worktree_dir=worktree_dir, harness=harness
        )
    answered = claims.answered_since_verdict(node_id) if result.action == Action.REVIEW else None
    ruled = claims.ruled_findings(node_id) if result.action == Action.REVIEW else []
    decisions = answered_decisions_of(claims.nodes, node_id) if result.token else []
    _emit(
        {
            "action": result.action.value,
            "reason": result.reason,
            "model": result.model,
            "route": result.route,
            **({"model_note": result.model_note} if result.model_note else {}),
            "job": result.job,
            "repos": list(result.repos),
            "branch": result.branch,
            "base": result.base,
            "bases": result.bases,
            "remotes": result.remotes,
            "sparse": result.sparse,
            "worktree": result.worktree,
            "worktrees": result.worktrees,
            "token": result.token,
            # On stdout, never stderr: a dispatcher reads `--json 2>&1` as one document.
            **({"codegraph": result.codegraph} if result.codegraph else {}),
            **({"uncommitted": result.uncommitted} if result.uncommitted else {}),
            **({"ranges": result.ranges} if result.ranges else {}),
            **({"answered_since_verdict": answered} if answered is not None else {}),
            **({"ruled": ruled} if ruled else {}),
            **({"decisions": decisions} if decisions else {}),
        },
        as_yaml=yaml_output or not json_output,
    )
    if result.action == Action.BLOCKED:
        raise typer.Exit(code=3)


@task_app.command("start-result")
def task_start_result(
    result: Path,
    wait: Annotated[
        int,
        typer.Option("--wait", min=0, help="Block up to this many seconds while the claim runs"),
    ] = 0,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a detached claim's result and exit with the claim's own code; `4` while it still
    runs and `5` when its process is gone with no result written."""
    starts = _starts_dir(_get_root(path)).resolve()
    result = result.resolve()
    if result.parent != starts or result.suffix != ".json":
        _stderr.print(
            f"[red]{escape(str(result))} is not a result `tm task start --detach` wrote[/red]"
        )
        raise typer.Exit(code=1)
    deadline = time.monotonic() + wait
    while True:
        try:
            written = json.loads(result.read_text())
        except OSError:
            written = None
        if written is not None:
            sys.stdout.write(written["stdout"])
            sys.stderr.write(written["stderr"])
            raise typer.Exit(code=written["exit"])
        try:
            record = json.loads(result.with_suffix(".pid").read_text())
        except OSError, ValueError:
            record = None
        if record is not None and not _runs(record):
            _stderr.print("the claim's process is gone and wrote no result")
            raise typer.Exit(code=START_DEAD)
        left = deadline - time.monotonic()
        if left <= 0:
            _stderr.print(f"the claim is still running: {escape(str(result))}")
            raise typer.Exit(code=START_RUNNING)
        time.sleep(min(1.0, left))
