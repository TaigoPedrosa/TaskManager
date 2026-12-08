from collections.abc import Callable
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import DecisionEffect, DecisionStatus, Ruling
from taskmanager.db.node_repo import NodeRepository

# How a decision's status reads everywhere a human sees it: the CLI table, `tm decision get`,
# the JSON and YAML rows.
DECISION_STATUS_LABELS: dict[DecisionStatus, str] = {
    DecisionStatus.OPEN: "Open",
    DecisionStatus.ANSWERED: "Answered",
    DecisionStatus.WITHDRAWN: "Withdrawn",
}


class DecisionOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    description: str = ""
    recommended: bool = False
    effect: DecisionEffect = DecisionEffect.NONE
    # What choosing it rules on each finding the decision names.
    ruling: Ruling | None = None


class DecisionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option: str | None = None
    text: str = ""
    rationale: str = ""
    answered_by: str
    answered_at: datetime


class DecisionData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    options: list[DecisionOption] = Field(default_factory=list)
    allow_custom: bool = True
    raised_by: str | None = None
    answer: DecisionAnswer | None = None
    withdrawn_reason: str = ""
    withdrawn_by: str | None = None
    withdrawn_at: datetime | None = None
    # The node the decision is about; `drop_edge` removes each blocked node's edge to it.
    subject: str | None = None
    # What a custom answer does, since it names no option to carry an effect.
    custom_effect: DecisionEffect = DecisionEffect.NONE
    # The findings an option's ruling applies to, each `<node>#<number>`.
    findings: list[str] = Field(default_factory=list)


def finding_ref(ref: str) -> tuple[str, int]:
    """`<node>#<number>` as the node and the finding's number."""
    node_id, _, number = ref.strip().rpartition("#")
    if not node_id or not number.isdigit() or int(number) < 1:
        raise ValueError(f"'{ref}' names no finding: write <node>#<number>")
    return node_id, int(number)


def read_decision(node: Node) -> DecisionData:
    raw: Any = node.frontmatter.get("decision") or {}
    return DecisionData.model_validate(raw)


def write_decision(node: Node, data: DecisionData) -> None:
    node.frontmatter["decision"] = data.model_dump(mode="json")


def _note(decision_id: str, data: DecisionData) -> str:
    answer = data.answer
    if answer is None:
        return decision_id
    label = next((o.label for o in data.options if o.key == answer.option), "a custom answer")
    said = answer.text or answer.rationale
    return f"{decision_id} answered {label}" + (f": {said}" if said else "")


def answered_decisions(
    node_id: str,
    parent_of: Callable[[str], str | None],
    edges_of: Callable[[str], list[tuple[str, bool]]],
    node_of: Callable[[str], Node | None],
) -> list[dict[str, Any]]:
    """Each answered decision the node or an ancestor depends on, with the owner's answer.

    `edges_of` lists an owner's `depends_on` targets, each flagged when it holds only the owner's
    landing. A decision is listed once, under the nearest owner that waited on it.
    """
    found: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    owner: str | None = node_id
    while owner is not None and owner not in seen:
        seen.add(owner)
        for dep, landing in edges_of(owner):
            node = node_of(dep)
            if dep in found or node is None or node.kind != NodeKind.DECISION:
                continue
            data = read_decision(node)
            answer = data.answer
            if answer is None or data.withdrawn_at is not None:
                continue
            label = next((o.label for o in data.options if o.key == answer.option), None)
            found[dep] = {
                "id": dep,
                "question": node.title,
                "option": answer.option,
                "label": label or "a custom answer",
                "note": "\n\n".join(t for t in (answer.text, answer.rationale) if t),
                "stage": "landing" if landing else "claim",
            }
        owner = parent_of(owner)
    return list(found.values())


def answered_decisions_of(node_repo: NodeRepository, node_id: str) -> list[dict[str, Any]]:
    def parent_of(owner: str) -> str | None:
        parents = node_repo.get_parent_ids(owner)
        return parents[0] if parents else None

    def edges_of(owner: str) -> list[tuple[str, bool]]:
        landing = set(node_repo.landing_dependencies(owner))
        return [(dep, dep in landing) for dep in node_repo.get_dependencies(owner)]

    return answered_decisions(node_id, parent_of, edges_of, node_repo.get_node)
