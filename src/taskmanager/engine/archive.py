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
from taskmanager.db.schema import (
    OwedMove,
    claude_ids_as_tiers_in_nodes,
    job_step_case,
    merge_words_in_ledger,
    move_owed,
    owed_moves,
    phases_in_merge_words,
    record_owed_moves,
)
from taskmanager.db.utils import lease_alive, parse_db_datetime
from taskmanager.engine import stores
from taskmanager.engine.claims import LIVE_JOBS
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import OperationError
from taskmanager.engine.stores import AUTO_ID_TABLES, IN_SUBTREE, SUBTREE_TABLES, Store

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
    brought back by `unarchive_spec` counts its hours from then, so it is not archived again
    at once."""
    if hours <= 0:
        return ArchiveSchedule([], None)
    keep_for = timedelta(hours=hours)
    due: list[str] = []
    boundaries: list[datetime] = []
    finished = completion_times(specs, ledger, FINISHED)
    brought_back = ledger.last_command_at(UNARCHIVE_COMMAND)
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
    """The archived nodes, read-only; `tm db migrate` keeps archive.db at state.db's schema."""
    stores.ensure(root, Store.archive)
    db = DatabaseManager(root / ".taskmanager")
    db.state_db = db.ledger_db = archive_path(root)
    with db.get_state_connection() as conn:
        conn.execute("PRAGMA query_only = ON")
    return NodeRepository(db)


def _stored(path: Path, spec_id: str) -> tuple[str, str] | None:
    """The kind and creation time of `spec_id` in the database at `path`, None when absent."""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT kind, created_at FROM nodes WHERE id = ?", (spec_id,)).fetchone()
    return None if row is None else (row[0], row[1])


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
    # An edge onto a DONE node reads as satisfied once the node is gone.
    blockers += [
        f"{source} depends on {target}, which is {status}"
        for source, target, status in conn.execute(
            f"""
            SELECT r.source_id, r.target_id, n.status FROM main.node_relations r
            JOIN main.nodes n ON n.id = r.target_id
            WHERE r.relation_type = 'depends_on' AND r.target_id IN {IN_SUBTREE}
            AND r.source_id NOT IN {IN_SUBTREE} AND n.status <> ?
            ORDER BY r.source_id, r.target_id
            """,
            (Status.DONE.value,),
        )
    ]
    blockers += [
        f"{source} supersedes {target}"
        for source, target in conn.execute(
            f"""
            SELECT source_id, target_id FROM main.node_relations
            WHERE relation_type = 'supersedes' AND target_id IN {IN_SUBTREE}
            AND source_id NOT IN {IN_SUBTREE} ORDER BY source_id, target_id
            """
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


def archived_owner(root: Path, node_id: str) -> str | None:
    """The top node of the archived tree that holds `node_id` (the spec it belongs to), None when
    archive.db does not hold it."""
    path = archive_path(root)
    if not path.exists() or _stored(path, node_id) is None:
        return None
    seen = {node_id}
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        while parent := conn.execute(
            "SELECT source_id FROM node_relations WHERE target_id = ? "
            "AND relation_type IN ('contains', 'depends_on') ORDER BY relation_type LIMIT 1",
            (node_id,),
        ).fetchone():
            if parent[0] in seen:
                break
            node_id = parent[0]
            seen.add(node_id)
    return node_id


def missing_node_error(root: Path, node_id: str) -> OperationError:
    """Why `node_id` cannot be read: archived with the spec that holds it, or not there."""
    if (owner := archived_owner(root, node_id)) is not None:
        return OperationError(
            f"'{node_id}' is archived: run tm spec unarchive {owner} to bring it back", 404
        )
    return OperationError(f"node '{node_id}' not found", 404)


def archive_blockers(root: Path, spec_id: str) -> list[str]:
    """Why `spec_id` cannot be archived now, one line each; empty when it can."""
    with DatabaseManager(root / ".taskmanager") as db:
        if _stored(db.state_db, spec_id) is None:
            return [f"spec '{spec_id}' is not in the hot databases"]
        with stores.subtree(db, spec_id, Store.hot) as conn:
            return _blockers(conn)


def _holds_table(conn: sqlite3.Connection, schema: str, table: str) -> bool:
    found = conn.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = ?", (table,)
    )
    return found.fetchone() is not None


def _holds_column(conn: sqlite3.Connection, schema: str, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA {schema}.table_info({table})"))


_ARCHIVED_FRONTMATTER: Final = (
    "CASE WHEN json_type(frontmatter_json, '$.land_on') IS NOT NULL THEN "
    "json_remove(json_set(frontmatter_json, '$.merge_on', "
    "json_extract(frontmatter_json, '$.land_on')), '$.land_on') ELSE frontmatter_json END"
)
_LANDING_AS_MERGE: Final = "CASE {0} WHEN 'landing' THEN 'merge' ELSE {0} END"


def _restore_into(conn: sqlite3.Connection, table: str, where: str) -> None:
    # An archive exported before DONE stores the end state as COMPLETED, and one exported before
    # the review moved ahead of a container's merge a status of LANDED, which the CHECK refuses:
    # `_owed_in` reads what such a node owes before the copy.
    # An archive exported before the merge words names a landing job's kind and steps by the old
    # words, which the jobs table's CHECK refuses.
    renamed = {
        "nodes": {
            "status": "CASE status WHEN 'COMPLETED' THEN 'DONE' WHEN 'LANDED' THEN 'DONE' "
            "ELSE status END",
            "claimed_from": "NULLIF(claimed_from, 'LANDED')",
            "resume_at": "NULLIF(resume_at, 'LANDED')",
        },
        "node_conditions": {"stage": _LANDING_AS_MERGE.format("stage")},
        "node_relations": {"stage": _LANDING_AS_MERGE.format("stage")},
        "external_relations": {"stage": _LANDING_AS_MERGE.format("stage")},
        "node_findings": {
            "source": _LANDING_AS_MERGE.format("source"),
            "at": f"CASE WHEN source = 'landing' THEN {_LANDING_AS_MERGE.format('at')} ELSE at END",
        },
        "jobs": {
            "kind": "CASE kind WHEN 'land' THEN 'merge' ELSE kind END",
            "step": job_step_case(),
        },
    }.get(table, {})
    added = {}
    if table == "nodes" and _holds_column(conn, "incoming", table, "land_order"):
        # An archive exported before the merge keys stores the repository order and the spec's
        # branch under their old names.
        renamed = {**renamed, "frontmatter_json": _ARCHIVED_FRONTMATTER}
        added = {"merge_order": "land_order"}
    stores.replace_into(conn, "incoming", "main", table, where, renamed=renamed, added=added)


def archive_spec(root: Path, spec_id: str) -> None:
    stores.ensure(root, Store.archive)
    hot = _stored(stores.path(root, Store.hot), spec_id)
    if hot is None:
        if _stored(archive_path(root), spec_id) is None:
            raise OperationError(f"spec '{spec_id}' not found", 404)
        return
    if hot[0] != NodeKind.SPEC.value:
        raise OperationError(f"'{spec_id}' is a {hot[0]}: only a spec is archived", 400)
    if blockers := archive_blockers(root, spec_id):
        raise OperationError(f"'{spec_id}' cannot be archived: {'; '.join(blockers)}", 409)
    stores.move(root, spec_id, Store.hot, Store.archive)


def unarchive_spec(root: Path, spec_id: str) -> None:
    stores.ensure(root, Store.archive)
    if _stored(archive_path(root), spec_id) is None:
        if _stored(stores.path(root, Store.hot), spec_id) is None:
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
    """Refuses before any write when a node in the archive at `incoming` shares its id with a
    different node here, in the hot databases or the archive."""
    stores.ensure(root, Store.archive)
    with (
        DatabaseManager(root / ".taskmanager") as db,
        closing(sqlite3.connect(db.state_db, factory=StateConnection)) as conn,
    ):
        check_state_schema(conn)
        conn.execute("ATTACH DATABASE ? AS archive", (str(archive_path(root)),))
        conn.execute("ATTACH DATABASE ? AS incoming", (str(incoming),))
        for store in ("main", "archive"):
            clash = conn.execute(
                f"SELECT i.id FROM incoming.nodes i JOIN {store}.nodes d ON d.id = i.id "
                "WHERE d.kind <> i.kind OR d.created_at <> i.created_at ORDER BY i.id LIMIT 1"
            ).fetchone()
            if clash is not None:
                raise OperationError(
                    f"'{clash[0]}' names a different node in the destination: nothing was restored",
                    409,
                )


def folded_rules_line(count: int) -> str:
    """What a restore says of the findings whose rule it made the last line of their text."""
    return (
        "folded the rule of 1 finding into its text"
        if count == 1
        else f"folded the rule of {count} findings into their text"
    )


def _retired_in(conn: sqlite3.Connection) -> list[str]:
    """An archive written before schema 18 keeps a finding's rule in its own column and the
    checks table: each rule becomes its finding's last line, as the migration folds it, and the
    check rows stay behind. One line for each kind."""
    lines = []
    held = {row[1] for row in conn.execute("PRAGMA incoming.table_info(node_findings)")}
    if "rule" in held:
        ruled = "trim(COALESCE(i.rule, '')) <> ''"
        folded = conn.execute(
            "UPDATE main.node_findings "
            "SET breaks = main.node_findings.breaks || char(10) || 'rule: ' || i.rule "
            "FROM incoming.node_findings i WHERE i.node_id = main.node_findings.node_id "
            f"AND i.number = main.node_findings.number AND {ruled}"
        ).rowcount
        if folded:
            lines.append(folded_rules_line(folded))
    if _holds_table(conn, "incoming", "node_checks"):
        (checks,) = conn.execute("SELECT COUNT(*) FROM incoming.node_checks").fetchone()
        if checks:
            lines.append(f"skipped {checks} check row tm no longer keeps")
    return lines


def _phases_in_merge_words(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        f"SELECT id, phases_json FROM main.jobs WHERE node_id IN {IN_SUBTREE} "
        "AND kind = 'merge' AND phases_json <> '[]'"
    ).fetchall()
    conn.executemany(
        "UPDATE main.jobs SET phases_json = ? WHERE id = ?",
        [(phases_in_merge_words(raw), job_id) for job_id, raw in rows],
    )


def _owed_in(conn: sqlite3.Connection) -> list[OwedMove]:
    """What each incoming node owes on code already on its target, read from the columns the
    incoming archive holds; one exported before a column existed reads it as unset."""
    held = {row[1] for row in conn.execute("PRAGMA incoming.table_info(nodes)")}
    columns = ", ".join(
        c if c in held else "NULL"
        for c in ("id", "kind", "status", "claimed_from", "resume_at", "on_target", "outcome")
    )
    return owed_moves(
        conn.execute(
            f"SELECT {columns} FROM incoming.nodes WHERE id IN {IN_SUBTREE} ORDER BY id"
        ).fetchall()
    )


def merge_archive(root: Path, incoming: Path, *, claude_ids: bool = False) -> list[str]:
    """Adds every spec of the archive at `incoming` to this one; what it holds already stays.
    `claude_ids` says `incoming` predates tiers, so the Claude ids its nodes hold are tiers.
    Returns one line for each kind of record it changed or left behind."""
    stores.ensure(root, Store.archive)
    with closing(sqlite3.connect(archive_path(root), factory=StateConnection)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("ATTACH DATABASE ? AS incoming", (str(incoming),))
        conn.execute("CREATE TEMP TABLE subtree AS SELECT id FROM incoming.nodes")
        with conn:
            moved = _owed_in(conn)
            for table, key in SUBTREE_TABLES:
                # An archive exported before a table existed holds none of its rows.
                if not _holds_table(conn, "incoming", table):
                    continue
                where = f"{key} IN {IN_SUBTREE}"
                if table in AUTO_ID_TABLES:
                    stores.append_into(conn, "incoming", "main", table, where)
                else:
                    _restore_into(conn, table, where)
            ends = f"source_id IN {IN_SUBTREE} AND target_id IN {IN_SUBTREE}"
            _restore_into(conn, "node_relations", ends)
            _restore_into(conn, "external_relations", "1")
            _phases_in_merge_words(conn)
            # As the state migration moves a stored one; an archived node is history, so no
            # decision follows.
            move_owed(conn, moved)
            stores.append_into(
                conn, "incoming", "main", "ledger_events", f"target_id IN {IN_SUBTREE}"
            )
            merge_words_in_ledger(conn, f"main.ledger_events WHERE target_id IN {IN_SUBTREE}")
            record_owed_moves(conn, moved)
            if claude_ids:
                claude_ids_as_tiers_in_nodes(conn, f"main.nodes WHERE id IN {IN_SUBTREE}")
            return _retired_in(conn)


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
