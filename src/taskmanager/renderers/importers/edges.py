from typing import Any

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import (
    Node,
    NodeRelation,
)
from taskmanager.core.status import ConditionStage
from taskmanager.db.node_repo import NodeRepository
from taskmanager.renderers.importers.nodes import REFUSED


class EdgeRules:
    node_repo: NodeRepository

    _MOVABLE = frozenset({(NodeKind.PLAN, NodeKind.SPEC), (NodeKind.TASK, NodeKind.PLAN)})

    def _reparents(self, existing: Node, parent: Node, move: bool) -> bool:
        """Whether `--move` re-parents `existing` under `parent`, as `tm task move` does."""
        stored = self.node_repo.get_parent_ids(existing.id)
        return (
            move
            and bool(stored)
            and parent.id not in stored
            and (existing.kind, parent.kind) in self._MOVABLE
        )

    def _refuse_reparent(self, existing: Node, parent: Node) -> None:
        """An import adds a parent edge and removes none, so a stored node it names under
        another parent would end with two."""
        stored = self.node_repo.get_parent_ids(existing.id)
        if not stored or parent.id in stored:
            return
        moves = {
            (NodeKind.PLAN, NodeKind.SPEC): f"tm plan move {existing.id} --spec {parent.id}",
            (NodeKind.TASK, NodeKind.PLAN): f"tm task move {existing.id} --plan {parent.id}",
        }
        move = moves.get((existing.kind, parent.kind))
        how = (
            f"move it with `{move}` or import with --move"
            if move
            else "an import never moves a node"
        )
        raise ValueError(
            f"{REFUSED}'{existing.id}' sits under '{stored[0]}', not '{parent.id}'; {how}"
        )

    @staticmethod
    def _parse_dep(dep: Any) -> tuple[str, ConditionStage]:
        """A dependency's id and stage: a bare id holds every step, `{id, stage: landing}` only
        the node's own landing."""
        # ValueError, not TypeError: every refusal in this module is caught as one and reported
        # as "nothing written" by the CLI and by callers that catch ValueError.
        if not isinstance(dep, dict):
            return str(dep), ConditionStage.CLAIM
        if set(dep) == {"id", "stage"} and dep["stage"] == ConditionStage.LANDING:
            return str(dep["id"]), ConditionStage.LANDING
        raise ValueError(
            f"{REFUSED}a dependency is a bare id, or {{id, stage: landing}} for one that holds "
            f"only the landing, not {dep!r}: an edge carries no gate, it waits for the "
            "dependency's code to land where this node builds"
        )

    def _refuse_landing_on_work(self, relations: list[NodeRelation], nodes: list[Node]) -> None:
        """A landing edge waits on a decision: one on work would let a node land past code its
        landing needs."""
        kinds = {n.id: n.kind for n in nodes}
        for r in relations:
            if r.stage != ConditionStage.LANDING:
                continue
            stored = self.node_repo.get_node(r.target_id)
            kind = kinds.get(r.target_id, stored.kind if stored else None)
            if kind != NodeKind.DECISION:
                raise ValueError(
                    f"{REFUSED}{r.source_id}'s landing waits on {r.target_id}, which is no "
                    "decision: only a decision holds a landing alone"
                )
