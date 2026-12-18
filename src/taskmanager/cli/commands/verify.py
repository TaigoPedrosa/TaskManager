import dataclasses
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import verify_app
from taskmanager.cli.common import (
    _JSON_OPTION,
    _YAML_OPTION,
    _AgentOption,
    _claims,
    _emit,
    _get_container,
    _get_root,
    _refusing,
    _resolve_task_id,
    _stderr,
    _TokenOption,
)
from taskmanager.core.enums import VerificationType
from taskmanager.core.models.verification import VerificationRecord, command_options
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.operations import OperationError, Operations
from taskmanager.engine.verification import result_line


def _row_options(
    type: VerificationType,
    tree: bool,
    count_pattern: str | None,
    min_tests: int | None,
    query_json: str | None,
) -> str | None:
    """The `codegraph_query_json` a row's option flags make, refusing a command option on a row
    that is not a test_command or that also names a query."""
    if (tree or count_pattern is not None or min_tests is not None) and (
        type != VerificationType.TEST_COMMAND or query_json is not None
    ):
        _stderr.print(
            "[red]--tree, --count-pattern and --min-tests take a test_command and no "
            "--query-json[/red]"
        )
        raise typer.Exit(code=1)
    return command_options(tree, count_pattern, min_tests) or query_json


@verify_app.command("add")
def verify_add(
    task_id: str,
    type: Annotated[
        VerificationType,
        typer.Option("--type", "-t", help="Verification type (e.g. file_exists, test_command)"),
    ],
    target: Annotated[str, typer.Option("--target", help="Target path or command")],
    pattern: Annotated[
        str | None, typer.Option("--pattern", help="Expected pattern or test command")
    ] = None,
    query_json: Annotated[
        str | None,
        typer.Option(
            "--query-json", help='A codegraph_query\'s flags as a JSON object: {"kind": "function"}'
        ),
    ] = None,
    tree: Annotated[
        bool,
        typer.Option(
            "--tree",
            help="Run a test_command with its cwd at a worktree of the task's repository at the ref",
        ),
    ] = False,
    count_pattern: Annotated[
        str | None,
        typer.Option(
            "--count-pattern",
            help="A test_command's regex with one group that reads how many tests ran",
        ),
    ] = None,
    min_tests: Annotated[
        int | None,
        typer.Option("--min-tests", help="The fewest tests the count read may be"),
    ] = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Add a check to a task: a path, a file's content, a test command or a codegraph query."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    options = _row_options(type, tree, count_pattern, min_tests, query_json)
    with _refusing():
        ops.add_verification(task_id, type, target, pattern, options, token)
    print(f"[green]Added {type.value} verification to task {task_id}[/green]")


@verify_app.command("list")
def verify_list(
    task_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List a task's verifications with the ids `tm verify remove` takes."""
    root = _get_root(path)
    node_repo = _get_container(root).get(NodeRepository)
    if node_repo.get_node(task_id) is None:
        _stderr.print(f"[red]Task '{task_id}' not found[/red]")
        raise typer.Exit(code=1)
    results = node_repo.last_verification_results([task_id])
    listed = [(v, results.get((task_id, v.row_key))) for v in node_repo.get_verifications(task_id)]
    if json_output or yaml_output:
        rows = [
            {
                "id": v.id,
                "type": v.verification_type.value,
                "target_path": v.target_path,
                "expected_pattern": v.expected_pattern,
                "codegraph_query_json": v.codegraph_query_json,
                "tree": v.tree,
                "count_pattern": v.count_pattern,
                "min_tests": v.min_tests,
                "last": last.last() if last else None,
            }
            for v, last in listed
        ]
        _emit(rows, yaml_output)
        return
    table = Table(title=f"Verifications of {escape(task_id)}")
    for column in ("ID", "Type", "Target", "Pattern", "Tree", "Min tests", "Last"):
        table.add_column(column)
    for v, last in listed:
        table.add_row(
            str(v.id),
            v.verification_type.value,
            escape(v.target_path),
            escape(v.expected_pattern or ""),
            "tree" if v.tree else "",
            str(v.min_tests or ""),
            escape(_last_cell(last)),
        )
    print(table)


def _last_cell(record: VerificationRecord | None) -> str:
    """`FAIL 1a2b3c4 own branch 2026-12-05 01:02 4.2 s cli`: how the row's latest run ended, the
    commit it read, whether that commit holds the node's own work, when, its seconds when it
    holds them, and by whom."""
    if record is None:
        return "never run"
    outcome = "PASS" if record.passed else "TIMEOUT" if record.timed_out else "FAIL"
    sha = record.commit_sha[:7] if record.commit_sha else "no commit"
    where = " own branch" if record.on_own_branch else ""
    took = "" if record.seconds is None else f" {record.seconds:.1f} s"
    return f"{outcome} {sha}{where} {record.ran_at:%Y-%m-%d %H:%M}{took} {record.ran_by}"


@verify_app.command("remove")
def verify_remove(
    task_id: str,
    verification_id: int,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove one verification by the id `tm verify list` shows."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.remove_verification(task_id, verification_id, token)
    print(f"[green]Removed verification {verification_id} from {escape(task_id)}[/green]")


@verify_app.command("replace")
def verify_replace(
    task_id: str,
    verification_id: int,
    finding: Annotated[int, typer.Option("--finding", help="The finding this row answers")],
    type: Annotated[VerificationType, typer.Option("--type", "-t", help="Verification type")],
    target: Annotated[str, typer.Option("--target", help="Target path or command")],
    pattern: Annotated[
        str | None, typer.Option("--pattern", help="Expected pattern or test command")
    ] = None,
    query_json: Annotated[
        str | None,
        typer.Option(
            "--query-json", help='A codegraph_query\'s flags as a JSON object: {"kind": "function"}'
        ),
    ] = None,
    tree: Annotated[
        bool,
        typer.Option(
            "--tree",
            help="Run a test_command with its cwd at a worktree of the task's repository at the ref",
        ),
    ] = False,
    count_pattern: Annotated[
        str | None,
        typer.Option(
            "--count-pattern",
            help="A test_command's regex with one group that reads how many tests ran",
        ),
    ] = None,
    min_tests: Annotated[
        int | None,
        typer.Option("--min-tests", help="The fewest tests the count read may be"),
    ] = None,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Replace one check in place from the fix step holding the task, naming the finding."""
    options = _row_options(type, tree, count_pattern, min_tests, query_json)
    with _refusing():
        _claims(_get_root(path), agent).replace_verification(
            task_id,
            verification_id,
            type,
            target,
            pattern,
            finding,
            options,
            agent=agent,
            token=token,
        )
    print(f"[green]Replaced verification {verification_id} of {escape(task_id)}[/green]")


@verify_app.command("run")
def verify_run(
    task_id: Annotated[str | None, typer.Argument(help="Task ID to verify")] = None,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help=(
                "Git ref to check the task's path verifications against (e.g. tm/<task-id>), "
                "read as-is with no fetch. Default: the node's own branch tm/<task-id> until it "
                "lands, then <remote>/<the branch the task's chain lands on>, fetched first, or "
                "that local branch with no remote. Exported to a test_command as TM_VERIFY_REF either way, beside UV_PROJECT_ENVIRONMENT and UV_NO_SYNC=1 when two or more rows run at one commit of a uv project."
            ),
        ),
    ] = None,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Run a task's checks against a ref; exit 1 when any fails, 2 when it has none."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    runtime_repo = container.get(RuntimeRepository)

    target_tid = task_id
    if not target_tid:
        try:
            target_tid = _resolve_task_id(runtime_repo, None)
        except typer.BadParameter:
            target_tid = None

    try:
        sets = ops.verify_sets(target_tid, ref=ref)
    except OperationError as exc:
        _stderr.print(f"[yellow]{escape(str(exc))}[/yellow]")
        raise typer.Exit(code=2) from exc
    all_passed = all(s.passed for s in sets)

    if json_output or yaml_output:
        _emit(
            {
                "passed": all_passed,
                "results": [dataclasses.asdict(r) for s in sets for r in s.results],
            },
            yaml_output,
        )
        raise typer.Exit(code=0 if all_passed else 1)

    for done in sets:
        if done.node_id != target_tid:
            typer.echo(f"{done.node_id}:")
        for r in done.results:
            typer.echo(result_line(r))
        tail = f", {done.shared} shared" if done.shared else ""
        typer.echo(
            f"ran {len(done.results)} rows in {done.seconds:.1f} s, {done.cached} cached{tail}"
        )

    if not all_passed:
        raise typer.Exit(code=1)
