"""A seeded task as a planner leaves it: it names a file, carries a check, and that check was seen
red where its work is absent, so discovery offers its implement claim."""

from datetime import UTC, datetime
from pathlib import Path

from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import MIGRATED_PROOF


def seeded_check(node_id: str) -> NodeVerification:
    """A row every landing passes, since nothing writes its path, and whose path the node
    declares."""
    return NodeVerification(
        node_id=node_id,
        verification_type=VerificationType.FILE_ABSENT,
        target_path=f"{node_id}.absent",
    )


def prove(nodes: NodeRepository, node_id: str) -> None:
    """Records the red that proves each of `node_id`'s rows not proved yet, with no run behind
    it, so no reader shows it as the row's last run."""
    proved = {
        r.row_key
        for r in nodes.get_verification_results(node_id)
        if not (r.passed or r.timed_out or r.on_own_branch)
    }
    ran_at = datetime.now(tz=UTC)
    nodes.add_verification_results(
        [
            VerificationRecord(
                node_id=node_id,
                row_key=v.row_key,
                commit_sha=None,
                on_own_branch=False,
                passed=False,
                timed_out=False,
                ran_at=ran_at,
                ran_by=MIGRATED_PROOF,
            )
            for v in nodes.get_verifications(node_id)
            if v.row_key not in proved
        ]
    )


def checked(nodes: NodeRepository, node_id: str) -> None:
    """`node_id` given `seeded_check` when it has no row, and every row it holds proved."""
    if not nodes.get_verifications(node_id):
        nodes.add_verification(seeded_check(node_id))
    prove(nodes, node_id)


def prove_tasks(nodes: NodeRepository, *node_ids: str) -> None:
    """`checked` for each of `node_ids`, or for every task `nodes` holds, as the test seeded
    them."""
    for node_id in node_ids or [n.id for n in nodes.list_nodes(NodeKind.TASK)]:
        checked(nodes, node_id)


def prove_estate(root: Path, *node_ids: str) -> None:
    """`prove_tasks` on the estate at `root`."""
    db = DatabaseManager(root / ".taskmanager")
    try:
        prove_tasks(NodeRepository(db), *node_ids)
    finally:
        db.close()
