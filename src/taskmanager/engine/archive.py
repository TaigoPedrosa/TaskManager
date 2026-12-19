"""Which finished specs the web leaves out of its counts, and when a finished spec with its whole
subtree may leave the hot databases for `archive.db` over `stores.move`.

The web reads the ledger and the clock on every snapshot rather than storing anything, so a spec
crosses into its archive without any write; `archive_spec` is the move that does write."""

import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, NamedTuple

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import LedgerEvent, Node
from taskmanager.core.status import DecisionStatus, Status
from taskmanager.db.connection import DatabaseManager, StateConnection, check_state_schema
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.utils import lease_alive, parse_db_datetime
from taskmanager.engine import stores
from taskmanager.engine.claims import LIVE_JOBS
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.deleted import UNDELETE_COMMAND
from taskmanager.engine.operations import OperationError
from taskmanager.engine.stores import (
    COLD,
    IN_SUBTREE,
    Store,
)

UNARCHIVE_COMMAND: Final = "unarchive"
FINISHED: Final = frozenset({Status.DONE, Status.ABANDONED, Status.SUPERSEDED})


class ArchiveSchedule(NamedTuple):
    # The finished specs past their keep time.
    due: list[str]
    # When the next finished spec still in view comes due.
    next_boundary: datetime | None


def completion_times(
    nodes: Iterable[Node],
    ledger: LedgerRepository,
    statuses: frozenset[Status] = frozenset({Status.DONE}),
) -> dict[str, datetime]:
    """When each node in one of `statuses` got there: the ledger's last move to one of them, or,
    for a node the ledger holds no such move for (finished before the ledger recorded
    transitions, or restored from an export that carried no completion time), its row's last
    update."""
    completed = {node.id: node for node in nodes if node.status in statuses}
    recorded = ledger.completed_at(completed, [status.value for status in statuses])
    return {
        node_id: recorded.get(node_id) or parse_db_datetime(node.updated_at)
        for node_id, node in completed.items()
    }


def archive_schedule(
    specs: Iterable[Node], ledger: LedgerRepository, now: datetime, hours: int
) -> ArchiveSchedule:
    """Which of `specs` are finished for longer than `hours`, and when the rest come due. A spec
    brought back by `unarchive_spec` or `undelete_spec` counts its hours from then, so it is not
    archived again at once."""
    if hours <= 0:
        return ArchiveSchedule([], None)
    keep_for = timedelta(hours=hours)
    due: list[str] = []
    boundaries: list[datetime] = []
    finished = completion_times(specs, ledger, FINISHED)
    brought_back = ledger.last_command_at(UNARCHIVE_COMMAND)
    for spec_id, at in ledger.last_command_at(UNDELETE_COMMAND).items():
        brought_back[spec_id] = max(at, brought_back.get(spec_id, at))
    for spec_id, completed_at in sorted(finished.items()):
        finished_at = max(completed_at, brought_back.get(spec_id, completed_at))
        if finished_at + keep_for <= now:
            due.append(spec_id)
        else:
            boundaries.append(finished_at + keep_for)
    return ArchiveSchedule(due, min(boundaries, default=None))


ARCHIVE_FILE: Final = Store.archive.file


def archive_path(root: Path) -> Path:
    return stores.path(root, Store.archive)


def archived_repo(root: Path) -> NodeRepository:
    """The archived nodes, read-only."""
    return stores.cold_repo(root, Store.archive)


def _blockers(conn: sqlite3.Connection) -> list[str]:
    blockers = [
        f"{node_id} is {status}, not finished"
        for node_id, status in conn.execute(
            f"""
            SELECT id, status FROM main.nodes WHERE id IN {IN_SUBTREE}
            AND IIF(kind = 'decision', status = ?, status NOT IN (?, ?, ?)) ORDER BY id
            """,
            (DecisionStatus.OPEN.value, *sorted(s.value for s in FINISHED)),
        )
    ]
    now = datetime.now(tz=UTC)
    blockers += [
        f"{node_id} holds a live lease"
        for node_id, ttl, beat in conn.execute(
            f"SELECT task_id, ttl_seconds, last_heartbeat FROM main.leases "
            f"WHERE task_id IN {IN_SUBTREE} ORDER BY task_id"
        )
        if lease_alive(ttl, parse_db_datetime(beat), now)
    ]
    live = ", ".join("?" for _ in LIVE_JOBS)
    blockers += [
        f"{node_id} has a {state} job"
        for node_id, state in conn.execute(
            f"SELECT node_id, state FROM main.jobs WHERE node_id IN {IN_SUBTREE} "
            f"AND state IN ({live}) ORDER BY node_id",
            sorted(s.value for s in LIVE_JOBS),
        )
    ]
    # An edge onto a DONE or SUPERSEDED node reads as satisfied once the node is gone.
    blockers += [
        f"{source} depends on {target}, which is {status}"
        for source, target, status in conn.execute(
            f"""
            SELECT r.source_id, r.target_id, n.status FROM main.node_relations r
            JOIN main.nodes n ON n.id = r.target_id
            WHERE r.relation_type = 'depends_on' AND r.target_id IN {IN_SUBTREE}
            AND r.source_id NOT IN {IN_SUBTREE} AND n.status NOT IN (?, ?)
            ORDER BY r.source_id, r.target_id
            """,
            (Status.DONE.value, Status.SUPERSEDED.value),
        )
    ]
    # A decision with dependents outside the subtree is not in it, so these are its edges out.
    blockers += [
        f"decision {decision} is open and also blocks nodes outside the spec"
        for (decision,) in conn.execute(
            f"""
            SELECT DISTINCT r.target_id FROM main.node_relations r
            JOIN main.nodes d ON d.id = r.target_id
            WHERE r.relation_type = 'depends_on' AND r.source_id IN {IN_SUBTREE}
            AND r.target_id NOT IN {IN_SUBTREE} AND d.kind = 'decision' AND d.status = ?
            ORDER BY r.target_id
            """,
            (DecisionStatus.OPEN.value,),
        )
    ]
    # A decision about a node blocks nothing, yet its answer may reopen that node.
    blockers += [
        f"decision {decision} is open about {subject}"
        for decision, subject in conn.execute(
            f"""
            SELECT id, json_extract(frontmatter_json, '$.decision.subject') FROM main.nodes
            WHERE kind = 'decision' AND status = ? AND id NOT IN {IN_SUBTREE}
            AND json_extract(frontmatter_json, '$.decision.subject') IN {IN_SUBTREE}
            ORDER BY id
            """,
            (DecisionStatus.OPEN.value,),
        )
    ]
    return blockers


_BRING_BACK: Final = {
    Store.archive: ("archived", "unarchive"),
    Store.deleted: ("deleted", "undelete"),
}


def cold_refusal(root: Path, node_id: str) -> str | None:
    """Why `node_id` is taken though no hot node holds it: a cold store holds it with its spec,
    and the verb that brings that spec back. None when neither cold store holds it."""
    if (found := stores.owner_in(root, node_id)) is None:
        return None
    store, owner = found
    state, verb = _BRING_BACK[store]
    return f"'{node_id}' is {state}: run tm spec {verb} {owner} to bring it back"


def missing_node_error(root: Path, node_id: str) -> OperationError:
    """Why `node_id` cannot be read: moved to a cold store with the spec that holds it, or not
    there."""
    if (refusal := cold_refusal(root, node_id)) is not None:
        return OperationError(refusal, 404)
    return OperationError(f"node '{node_id}' not found", 404)


def archive_blockers(root: Path, spec_id: str) -> list[str]:
    """Why `spec_id` cannot be archived now, one line each; empty when it can."""
    with DatabaseManager(root / ".taskmanager") as db:
        if stores.stored(db.state_db, spec_id) is None:
            return [f"spec '{spec_id}' is not in the hot databases"]
        with stores.subtree(db, spec_id, Store.hot) as conn:
            return _blockers(conn)


def archive_spec(root: Path, spec_id: str) -> None:
    stores.ensure(root, Store.archive)
    hot = stores.stored(stores.path(root, Store.hot), spec_id)
    if hot is None:
        if stores.stored(archive_path(root), spec_id) is None:
            raise OperationError(f"spec '{spec_id}' not found", 404)
        return
    if hot[0] != NodeKind.SPEC.value:
        raise OperationError(f"'{spec_id}' is a {hot[0]}: only a spec is archived", 400)
    if blockers := archive_blockers(root, spec_id):
        raise OperationError(f"'{spec_id}' cannot be archived: {'; '.join(blockers)}", 409)
    stores.move(root, spec_id, Store.hot, Store.archive)


def unarchive_spec(root: Path, spec_id: str) -> None:
    stores.ensure(root, Store.archive)
    if stores.stored(archive_path(root), spec_id) is None:
        if stores.stored(stores.path(root, Store.hot), spec_id) is None:
            raise OperationError(f"spec '{spec_id}' not found", 404)
        return
    stores.move(root, spec_id, Store.archive, Store.hot)
    with DatabaseManager(root / ".taskmanager") as db:
        LedgerRepository(db).append(
            LedgerEvent(
                timestamp=datetime.now(tz=UTC),
                actor_id="tm",
                command=UNARCHIVE_COMMAND,
                target_id=spec_id,
            )
        )


def refuse_clashing_archive(root: Path, incoming: Path) -> None:
    """Refuses before any write when a node in the cold store at `incoming` shares its id with a
    different node here, in the hot databases or a cold store."""
    with (
        DatabaseManager(root / ".taskmanager") as db,
        closing(sqlite3.connect(db.state_db, factory=StateConnection)) as conn,
    ):
        check_state_schema(conn)
        # A cold store this estate never made holds nothing to clash with, and stays unmade.
        held = [Store.hot, *(cold for cold in COLD if stores.path(root, cold).exists())]
        for cold in held[1:]:
            conn.execute(f"ATTACH DATABASE ? AS {cold.state}", (str(stores.path(root, cold)),))
        conn.execute("ATTACH DATABASE ? AS incoming", (str(incoming),))
        for store in held:
            clash = conn.execute(
                f"SELECT i.id FROM incoming.nodes i JOIN {store.state}.nodes d ON d.id = i.id "
                "WHERE d.kind <> i.kind OR d.created_at <> i.created_at ORDER BY i.id LIMIT 1"
            ).fetchone()
            if clash is not None:
                raise OperationError(
                    f"'{clash[0]}' names a different node in the destination: nothing was restored",
                    409,
                )


def archive_due(
    root: Path, now: datetime, on_failure: Callable[[str, Exception], None] | None = None
) -> list[str]:
    """Archives each finished spec that has been so for `archive.automatically_after_hours` and
    has no blocker, leaves the rest to a later call, and returns the ids it archived. A spec that
    cannot be moved goes to `on_failure` and the others carry on: this runs beside commands that
    have their own work to do."""
    hours = ConfigStore(root).project().archive.automatically_after_hours
    with DatabaseManager(root / ".taskmanager") as db:
        specs = NodeRepository(db).list_nodes(kind=NodeKind.SPEC)
        due = archive_schedule(specs, LedgerRepository(db), now, hours).due
    archived = []
    for spec_id in due:
        try:
            if not archive_blockers(root, spec_id):
                archive_spec(root, spec_id)
                archived.append(spec_id)
        except Exception as exc:  # noqa: BLE001
            if on_failure is not None:
                on_failure(spec_id, exc)
    return archived
