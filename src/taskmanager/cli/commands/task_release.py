from pathlib import Path
from typing import Annotated

import typer
from rich import print

from taskmanager.cli.app import task_app
from taskmanager.cli.commands.decision import print_raised_hints
from taskmanager.cli.common import _claims, _csv, _get_root, _refusing
from taskmanager.core.models import Condition
from taskmanager.core.status import ConditionStage
from taskmanager.engine.claims import Blocker, DecisionSpec


@task_app.command("release")
def task_release(
    node_id: str,
    blocked: Annotated[
        bool, typer.Option("--blocked", help="The step stopped on what the flags below name")
    ] = False,
    depends: Annotated[
        str | None, typer.Option("--depends", help="Comma-separated ids it now waits on")
    ] = None,
    decision: Annotated[
        str | None, typer.Option("--decision", help="The question it now waits on")
    ] = None,
    decision_file: Annotated[
        Path | None,
        typer.Option("--decision-file", help="Read the question it now waits on from a file"),
    ] = None,
    option: Annotated[
        list[str] | None,
        typer.Option("--option", help="'key|Label|description|effect' for --decision, repeatable"),
    ] = None,
    recommend: Annotated[str | None, typer.Option("--recommend")] = None,
    needs: Annotated[
        str | None, typer.Option("--needs", help="The state a --command condition checks")
    ] = None,
    command: Annotated[
        str | None, typer.Option("--command", help="Exits 0 once --needs holds")
    ] = None,
    stage: Annotated[
        ConditionStage, typer.Option("--stage", help="claim or landing")
    ] = ConditionStage.CLAIM,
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
    """Give a step back. Alone it is a transient failure, counted; with --blocked it names what
    the node now waits on and writes it in the same call."""
    if decision is not None and decision_file is not None:
        raise typer.BadParameter("give --decision or --decision-file, not both")
    if decision_file is not None:
        decision = decision_file.read_text(encoding="utf-8")
    named = bool(_csv(depends) or decision or needs or command)
    if named and not blocked:
        raise typer.BadParameter(
            "--depends, --decision, --decision-file and --needs/--command go with --blocked"
        )
    if blocked and not named:
        raise typer.BadParameter(
            "--blocked names what the node waits on: --depends <ids>, --decision <question>, --decision-file <path> "
            "or --needs <state> --command <check>"
        )
    if (needs is None) != (command is None):
        raise typer.BadParameter("--needs and --command go together")
    blocker = (
        Blocker(
            depends=_csv(depends),
            decision=(
                DecisionSpec(question=decision, options=option or [], recommend=recommend)
                if decision
                else None
            ),
            condition=(
                Condition(node_id=node_id, idx=0, needs=needs, command=command, stage=stage)
                if needs is not None and command is not None
                else None
            ),
        )
        if blocked
        else None
    )
    root = _get_root(path)
    with _refusing():
        status = _claims(root, agent).release(node_id, blocked=blocker, agent=agent, token=token)
    print(f"[green]{node_id} is {status.value}[/green]")
    if decision:
        print_raised_hints(root, node_id)
