from typing import TYPE_CHECKING

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import EXITS, DecisionEffect, Status
from taskmanager.engine.decisions.model import DecisionOption, read_decision
from taskmanager.engine.snapshot import stored_status

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations


def stranded_dependents(ops: Operations, node_id: str) -> list[str]:
    """Nodes whose own edge points at `node_id` and that still have work ahead of them."""
    stranded = []
    for dependent_id in ops.node_repo.get_blocked_by(node_id):
        dependent = ops.node_repo.get_node(dependent_id)
        if dependent is None or dependent.kind == NodeKind.DECISION:
            continue
        status = stored_status(dependent)
        if status != Status.COMPLETED and status not in EXITS:
            stranded.append(dependent_id)
    return stranded


# A failed decision raised before its reopen option was keyed `reopen` keys it `investigate`.
_FAILED_OPTION_KEYS = ({"abandon", "reopen"}, {"abandon", "investigate"})


def last_failed_decision(ops: Operations, node_id: str) -> Node | None:
    """The newest failed decision raised for `node_id`, whatever became of it."""
    raised = [
        d
        for d in ops.node_repo.list_nodes(NodeKind.DECISION)
        if (data := read_decision(d)).raised_by == node_id
        and data.subject == node_id
        and {o.key for o in data.options} in _FAILED_OPTION_KEYS
    ]
    return max(raised, key=lambda d: (d.created_at, d.id), default=None)


def open_failed_decision(ops: Operations, node_id: str, reason: str, evidence: str) -> str:
    return ops.add_decision(
        f"{node_id} failed: abandon, or reopen?",
        context=f"{reason}\n\n{evidence}".strip(),
        options=[
            DecisionOption(
                key="abandon",
                label="Abandon it",
                description="The work is dropped; anything depending on it gets its own ruling.",
                effect=DecisionEffect.ABANDON,
            ),
            DecisionOption(
                key="reopen",
                label=(
                    "Reopen: back to the work, review, landing and failed-step counts cleared, "
                    "the investigation count kept"
                ),
                description="This answer becomes its note.",
                effect=DecisionEffect.REOPEN,
            ),
        ],
        raised_by=node_id,
        blocks=[node_id],
        subject=node_id,
        custom_effect=DecisionEffect.REOPEN,
    )


def open_stranded_decision(
    ops: Operations, node_id: str, status: Status, dependents: list[str]
) -> str:
    return ops.add_decision(
        f"{node_id} was {status}: drop the edge, defer, or abandon the dependents?",
        options=[
            DecisionOption(
                key="drop_edge",
                label="Drop the edge",
                description=f"Each dependent stops waiting on {node_id}.",
                effect=DecisionEffect.DROP_EDGE,
            ),
            DecisionOption(
                key="defer",
                label="Defer the dependents",
                effect=DecisionEffect.DEFER,
            ),
            DecisionOption(
                key="abandon",
                label="Abandon the dependents",
                effect=DecisionEffect.ABANDON,
            ),
        ],
        raised_by=node_id,
        blocks=dependents,
        subject=node_id,
    )
