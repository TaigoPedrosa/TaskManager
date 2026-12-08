import json
import os
from pathlib import Path
from typing import Annotated, cast

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import decision_app
from taskmanager.cli.common import (
    _emit,
    _get_container,
    _get_root,
    _live_web_record,
    _node_row,
    _refusing,
    _stderr,
    _text_input,
)
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import ConditionStage, DecisionStatus
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.decisions import DECISION_STATUS_LABELS, read_decision
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import stored_status


def _print_waiting_hints(root: Path, decision_id: str, raiser: str | None) -> None:
    """On stderr, so the id on stdout stays the one line a script captures."""
    if raiser is not None:
        _stderr.print(f"wait for the answer: tm monitor --session {escape(raiser)}")
    _stderr.print(f"answer it: tm decision answer {escape(decision_id)} --option <key>")
    record = _live_web_record(root)
    if record is not None:
        _stderr.print(f"board: {escape(record['url'])}")


def print_raised_hints(root: Path, node_id: str) -> None:
    """The hints for the decision a blocked release of `node_id` raised, the newest open one."""
    nodes = _get_container(root).get(NodeRepository)
    raised = [
        d
        for d in nodes.list_nodes(kind=NodeKind.DECISION)
        if stored_status(d) == DecisionStatus.OPEN and read_decision(d).raised_by == node_id
    ]
    if raised:
        newest = max(raised, key=lambda d: (d.created_at, d.id))
        _print_waiting_hints(root, newest.id, node_id)


def _ids(listed: str | None) -> list[str]:
    return [t.strip() for t in listed.split(",") if t.strip()] if listed else []


@decision_app.command("add")
def decision_add(
    question: Annotated[str | None, typer.Argument(help="The question, or --question-file")] = None,
    question_file: Annotated[
        Path | None, typer.Option("--question-file", help="Read the question from a file")
    ] = None,
    slug: Annotated[str | None, typer.Option("--slug", "-s")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p")] = 50,
    context: Annotated[str | None, typer.Option("--context")] = None,
    context_file: Annotated[Path | None, typer.Option("--context-file")] = None,
    option: Annotated[
        list[str] | None,
        typer.Option(
            "--option",
            help="'key|Label|description|effect|ruling', repeatable; the ruling is upheld, "
            "dismissed or minor",
        ),
    ] = None,
    recommend: Annotated[str | None, typer.Option("--recommend")] = None,
    no_custom: Annotated[bool, typer.Option("--no-custom")] = False,
    raised_by: Annotated[str | None, typer.Option("--raised-by")] = None,
    blocks: Annotated[str | None, typer.Option("--blocks", help="Comma-separated task ids")] = None,
    blocks_landing: Annotated[
        str | None,
        typer.Option("--blocks-landing", help="Comma-separated ids whose landing alone it holds"),
    ] = None,
    findings: Annotated[
        str | None,
        typer.Option(
            "--findings", help="Comma-separated <node>#<n>: what an option's ruling rules"
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Raise a question for a person to answer, optionally holding tasks until it is answered."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    text = _text_input(question, question_file, "the question", "--question-file")
    raised_by = raised_by or os.environ.get("TM_SESSION") or None
    ctx = context_file.read_text(encoding="utf-8") if context_file else context
    with _refusing():
        decision_id = ops.add_decision(
            text,
            slug,
            priority,
            ctx,
            option,
            recommend,
            not no_custom,
            raised_by,
            _ids(blocks),
            blocks_landing=_ids(blocks_landing),
            findings=_ids(findings),
        )
    print(f"[green]Raised decision {decision_id}[/green]")
    _print_waiting_hints(root, decision_id, raised_by)


@decision_app.command("list")
def decision_list(
    status: Annotated[
        str | None, typer.Option("--status", help="open, answered or withdrawn")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List decisions, optionally by status."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    decisions = node_repo.list_nodes(kind=NodeKind.DECISION)
    status_map = {
        "open": DecisionStatus.OPEN,
        "answered": DecisionStatus.ANSWERED,
        "withdrawn": DecisionStatus.WITHDRAWN,
    }
    if status:
        wanted = status_map.get(status.lower())
        if wanted is None:
            raise typer.BadParameter("--status is one of: open, answered, withdrawn")
        decisions = [d for d in decisions if stored_status(d) == wanted]
    if json_output or yaml_output:
        _emit([_node_row(d) for d in decisions], yaml_output)
        return
    table = Table(title="Decisions")
    table.add_column("ID", style="cyan")
    table.add_column("Question")
    table.add_column("Status", style="yellow")
    table.add_column("Priority", justify="right")
    for d in decisions:
        label = DECISION_STATUS_LABELS.get(cast("DecisionStatus", d.status), d.status.value)
        table.add_row(escape(d.id), escape(d.title), label, str(d.priority))
    print(table)


@decision_app.command("get")
def decision_get(
    decision_id: str,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one decision, its options and its answer."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    node = node_repo.get_node(decision_id)
    if node is None or node.kind != NodeKind.DECISION:
        _stderr.print(f"[red]Decision '{decision_id}' not found[/red]")
        raise typer.Exit(code=1)
    data = read_decision(node)
    label = DECISION_STATUS_LABELS.get(cast("DecisionStatus", node.status), node.status.value)
    if json_output or yaml_output:
        doc = _node_row(node)
        doc["decision"] = json.loads(data.model_dump_json())
        doc["blocked_tasks"] = node_repo.get_blocked_by(decision_id)
        doc["landing_blocked"] = node_repo.landing_blocked(decision_id)
        _emit(doc, yaml_output)
        return
    print(f"[bold cyan]Decision:[/] {node.id}")
    print(f"[bold]Question:[/] {escape(node.title)}")
    print(f"[bold]Status:[/] {label}")
    if data.findings:
        print(f"[bold]Rules on:[/] {escape(', '.join(data.findings))}")
    for opt in data.options:
        mark = " (recommended)" if opt.recommended else ""
        ruling = f" [rules {opt.ruling}]" if opt.ruling else ""
        print(f"  - {opt.key}: {escape(opt.label)}{escape(ruling)}{mark}")
    if data.answer:
        print(f"[bold]Answer:[/] {escape(data.answer.option or data.answer.text)}")
        for heading, said in (("Note", data.answer.text), ("Rationale", data.answer.rationale)):
            if said:
                print(f"[bold]{heading}:[/] {escape(said)}")


@decision_app.command("answer")
def decision_answer(
    decision_id: str,
    option: Annotated[str | None, typer.Option("--option")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    custom: Annotated[str | None, typer.Option("--custom")] = None,
    rationale: Annotated[str, typer.Option("--rationale")] = "",
    by: Annotated[str, typer.Option("--by")] = "cli",
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a decision with an option or free text; the tasks it held become claimable."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    if (option is None) == (custom is None):
        raise typer.BadParameter("give --option <key> or --custom <text>, not both or neither")
    text = custom if custom is not None else (note or "")
    with _refusing():
        ops.answer_decision(decision_id, option, text, rationale, by)
    print(f"[green]Answered {decision_id}[/green]")


@decision_app.command("reopen")
def decision_reopen(
    decision_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Reopen an answered decision; the tasks it held wait again."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.reopen_decision(decision_id)
    print(f"[green]Reopened {decision_id}[/green]")


@decision_app.command("withdraw")
def decision_withdraw(
    decision_id: str,
    reason: Annotated[str, typer.Option("--reason")] = "",
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Withdraw a decision that no longer needs an answer."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.withdraw_decision(decision_id, reason)
    print(f"[green]Withdrew {decision_id}[/green]")


@decision_app.command("block")
def decision_block(
    decision_id: str,
    tasks: Annotated[str, typer.Option("--tasks", help="Comma-separated task ids")],
    landing: Annotated[
        bool, typer.Option("--landing", help="Hold only each task's own landing")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Make tasks wait on a decision; a task mid-step waits from the end of that step."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    ids = _ids(tasks)
    stage = ConditionStage.LANDING if landing else ConditionStage.CLAIM
    with _refusing():
        ops.link_decision(decision_id, add=ids, stage=stage)
    held = "landing" if landing else "next step"
    print(f"[green]{', '.join(ids)} now wait on {decision_id} for their {held}[/green]")


@decision_app.command("unblock")
def decision_unblock(
    decision_id: str,
    tasks: Annotated[str, typer.Option("--tasks", help="Comma-separated task ids")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Stop tasks waiting on a decision."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    ids = _ids(tasks)
    with _refusing():
        ops.link_decision(decision_id, remove=ids)
    print(f"[green]{', '.join(ids)} no longer wait on {decision_id}[/green]")
