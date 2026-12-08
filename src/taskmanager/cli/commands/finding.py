import sys
from pathlib import Path
from typing import Annotated

import typer
from rich import print
from rich.markup import escape
from rich.table import Table

from taskmanager.cli.app import finding_app
from taskmanager.cli.common import (
    _AgentOption,
    _claims,
    _emit,
    _get_container,
    _get_root,
    _refusing,
    _stderr,
    _TokenOption,
)
from taskmanager.core.status import FindingState, Severity
from taskmanager.db.node_repo import NodeRepository

RULE_REFUSAL = (
    "`--rule` is not a flag tm keeps: state the rule in `--breaks`. Nothing was written.\n"
)


def _rule_retired(value: str | None) -> None:
    """Refuses `--rule` while the command line is parsed, before any store opens."""
    if value is not None:
        sys.stderr.write(RULE_REFUSAL)
        raise typer.Exit(code=1)


@finding_app.command("add")
def finding_add(
    node_id: str,
    at: Annotated[str, typer.Option("--at", help="Where it is: <file>:<symbol>")],
    breaks: Annotated[str, typer.Option("--breaks", help="What breaks, in one line")],
    blocking: Annotated[
        bool, typer.Option("--blocking", help="The node must not land as it is")
    ] = False,
    minor: Annotated[
        bool, typer.Option("--minor", help="Landing as it is breaks nothing; fixed after")
    ] = False,
    _rule: Annotated[
        str | None, typer.Option("--rule", hidden=True, callback=_rule_retired)
    ] = None,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Record one finding of the review step holding the node; prints its number."""
    if blocking == minor:
        raise typer.BadParameter("give exactly one of --blocking or --minor")
    severity = Severity.BLOCKING if blocking else Severity.MINOR
    with _refusing():
        found = _claims(_get_root(path), agent).add_finding(
            node_id, severity, at, breaks, agent=agent, token=token
        )
    print(found.number)


@finding_app.command("close")
def finding_close(
    node_id: str,
    number: int,
    commit: Annotated[str, typer.Option("--commit", help="The commit on the branch that fixed it")],
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a finding with the commit that fixed it."""
    with _refusing():
        _claims(_get_root(path), agent).answer_finding(
            node_id, number, FindingState.CLOSED, commit, agent=agent, token=token
        )
    print(f"[green]{node_id} #{number} is closed[/green]")


@finding_app.command("dispute")
def finding_dispute(
    node_id: str,
    number: int,
    evidence: Annotated[
        str, typer.Option("--evidence", help="What was read that refutes it, and the search")
    ],
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a finding judged wrong with the evidence that refutes it; the code stays."""
    with _refusing():
        _claims(_get_root(path), agent).answer_finding(
            node_id, number, FindingState.DISPUTED, evidence, agent=agent, token=token
        )
    print(f"[green]{node_id} #{number} is disputed[/green]")


@finding_app.command("reopen")
def finding_reopen(
    node_id: str,
    number: int,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Open an answered finding again, when the review finds it still holds."""
    with _refusing():
        _claims(_get_root(path), agent).reopen_finding(node_id, number, agent=agent, token=token)
    print(f"[green]{node_id} #{number} is open[/green]")


@finding_app.command("list")
def finding_list(
    node_id: str,
    open_only: Annotated[bool, typer.Option("--open", help="Only those still open")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A node's findings, with the number each answer names."""
    node_repo = _get_container(_get_root(path)).get(NodeRepository)
    if node_repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    rows = [
        f.model_dump(mode="json", exclude={"node_id"})
        for f in node_repo.get_findings(node_id)
        if not open_only or f.state == FindingState.OPEN
    ]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    table = Table(title=f"Findings of {escape(node_id)}")
    for column in ("#", "Severity", "State", "At", "Breaks", "Answer", "Ruling"):
        table.add_column(column)
    for r in rows:
        table.add_row(
            str(r["number"]),
            str(r["severity"]),
            str(r["state"]),
            escape(str(r["at"])),
            escape(str(r["breaks"])),
            escape(str(r["answer"] or "")),
            escape(f"{r['ruling']} by {r['ruled_by']}" if r["ruling"] else ""),
        )
    print(table)
