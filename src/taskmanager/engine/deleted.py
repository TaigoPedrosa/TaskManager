"""Trash: a spec that put nothing on its target leaves the hot or the archive store for
`deleted.db` with its whole subtree and its history, over `stores.move`, and comes back to the
store it left. The `deletions` table of `deleted.db` logs where each came from, who deleted it
and why; its id stays taken while it is there."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import IN_STEP, DecisionStatus, JobKind, JobState, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.utils import lease_alive, parse_db_datetime, to_db_timestamp
from taskmanager.engine import stores
from taskmanager.engine.claims import LIVE_JOBS
from taskmanager.engine.config import ConfigStore, ProjectConfig
from taskmanager.engine.operations import OperationError
from taskmanager.engine.stores import COLD, IN_SUBTREE, Store

DELETE_COMMAND: Final = "spec_delete"
UNDELETE_COMMAND: Final = "spec_undelete"
# Where a delete looks for the spec, in this order.
_FROM: Final = (Store.hot, Store.archive)
_SQUASH_LINE: Final = re.compile(r"^squash: ", re.MULTILINE)


def _home(root: Path, spec_id: str) -> tuple[Store, str] | None:
    """The store a delete takes `spec_id` from, with the kind it holds it as."""
    for cold in COLD:
        stores.ensure(root, cold)
    for store in _FROM:
        if (found := stores.stored(stores.path(root, store), spec_id)) is not None:
            return store, found[0]
    return None


def _edges(src: Store) -> str:
    """Every edge that may touch the subtree: the source's own and each pending one."""
    pending = [
        f"SELECT source_id, target_id, relation_type FROM {c.state}.external_relations"
        for c in COLD
    ]
    return " UNION ".join(
        [f"SELECT source_id, target_id, relation_type FROM {src.state}.node_relations", *pending]
    )


def _on_target(
    conn: sqlite3.Connection, spec_id: str, src: Store, branches: ProjectConfig
) -> list[str]:
    """What a node of the subtree put on the spec's target. A reopen clears `on_target` while the
    commit stays, so a merge job that succeeded onto the target counts too."""
    state = src.state
    on_target, merge_on = conn.execute(
        f"SELECT on_target, json_extract(frontmatter_json, '$.merge_on') FROM {state}.nodes "
        "WHERE id = ?",
        (spec_id,),
    ).fetchone()
    blockers = [f"{spec_id} is on its target"] if on_target else []
    merge = conn.execute(
        f"SELECT content FROM {state}.node_sections WHERE node_id = ? AND section_key = 'merge'",
        (spec_id,),
    ).fetchone()
    if merge is not None and _SQUASH_LINE.search(merge[0]):
        blockers.append(f"{spec_id}:merge records a squash onto its target")
    blockers += [
        f"{node_id} merges onto the spec's target and is on it"
        for (node_id,) in conn.execute(
            f"SELECT id FROM {state}.nodes WHERE id IN {IN_SUBTREE} AND id <> ? "
            "AND merge = 'spec' AND on_target = 1 ORDER BY id",
            (spec_id,),
        )
    ]
    blockers += [
        f"{node_id}'s merge job {job_id} put it on {target}"
        for job_id, node_id, repo, target in conn.execute(
            f"SELECT id, node_id, repo, target FROM {state}.jobs WHERE node_id IN {IN_SUBTREE} "
            "AND kind = ? AND state = ? ORDER BY node_id, id",
            (JobKind.MERGE.value, JobState.SUCCEEDED.value),
        )
        if target == (merge_on or branches.default_branch(repo))
    ]
    return blockers


def _held(conn: sqlite3.Connection, src: Store) -> list[str]:
    """What is running on the subtree now."""
    state = src.state
    in_step = ", ".join("?" for _ in IN_STEP)
    blockers = [
        f"{node_id} is {status}, in a step"
        for node_id, status in conn.execute(
            f"SELECT id, status FROM {state}.nodes WHERE id IN {IN_SUBTREE} "
            f"AND status IN ({in_step}) ORDER BY id",
            sorted(s.value for s in IN_STEP),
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
        f"{node_id} has a {job_state} job"
        for node_id, job_state in conn.execute(
            f"SELECT node_id, state FROM {state}.jobs WHERE node_id IN {IN_SUBTREE} "
            f"AND state IN ({live}) ORDER BY node_id",
            sorted(s.value for s in LIVE_JOBS),
        )
    ]
    return blockers


def _open_decisions(conn: sqlite3.Connection, src: Store) -> list[str]:
    state = src.state
    is_open = (DecisionStatus.OPEN.value,)
    blockers = [
        f"decision {decision} is open"
        for (decision,) in conn.execute(
            f"SELECT id FROM {state}.nodes WHERE id IN {IN_SUBTREE} AND kind = 'decision' "
            "AND status = ? ORDER BY id",
            is_open,
        )
    ]
    # A decision with dependents outside the subtree is not in it, so these are its edges out.
    blockers += [
        f"decision {decision} is open and also blocks nodes outside the spec"
        for (decision,) in conn.execute(
            f"""
            SELECT DISTINCT r.target_id FROM {state}.node_relations r
            JOIN {state}.nodes d ON d.id = r.target_id
            WHERE r.relation_type = 'depends_on' AND r.source_id IN {IN_SUBTREE}
            AND r.target_id NOT IN {IN_SUBTREE} AND d.kind = 'decision' AND d.status = ?
            ORDER BY r.target_id
            """,
            is_open,
        )
    ]
    blockers += [
        f"decision {decision} is open about {subject}"
        for decision, subject in conn.execute(
            f"""
            SELECT id, json_extract(frontmatter_json, '$.decision.subject') FROM main.nodes
            WHERE kind = 'decision' AND status = ? AND id NOT IN {IN_SUBTREE}
            AND json_extract(frontmatter_json, '$.decision.subject') IN {IN_SUBTREE}
            ORDER BY id
            """,
            is_open,
        )
    ]
    return blockers


def _hot_edges(conn: sqlite3.Connection, src: Store) -> list[str]:
    """The edges between the subtree and a hot node outside it that the delete would break. An
    edge from an archived node, and a `supersedes` edge into the subtree, hold nothing."""
    hot_outside = f"IN (SELECT id FROM main.nodes WHERE id NOT IN {IN_SUBTREE})"
    # A dependency on a superseded node is met, so its dependent reads the same once it is gone.
    blockers = [
        f"{source} depends on {target}, which is {status}"
        for source, target, status in conn.execute(
            f"""
            SELECT e.source_id, e.target_id, n.status FROM ({_edges(src)}) e
            JOIN {src.state}.nodes n ON n.id = e.target_id
            WHERE e.relation_type = 'depends_on' AND e.target_id IN {IN_SUBTREE}
            AND e.source_id {hot_outside} AND n.status <> ?
            ORDER BY e.source_id, e.target_id
            """,
            (Status.SUPERSEDED.value,),
        )
    ]
    # The superseded node would read as SUPERSEDED with no successor while its dependents read
    # as met.
    blockers += [
        f"{source} supersedes {target}, a hot node outside the spec"
        for source, target in conn.execute(
            f"""
            SELECT e.source_id, e.target_id FROM ({_edges(src)}) e
            WHERE e.relation_type = 'supersedes' AND e.source_id IN {IN_SUBTREE}
            AND e.target_id {hot_outside}
            ORDER BY e.source_id, e.target_id
            """
        )
    ]
    return blockers


def _blockers(
    conn: sqlite3.Connection, spec_id: str, src: Store, branches: ProjectConfig
) -> list[str]:
    (status,) = conn.execute(
        f"SELECT status FROM {src.state}.nodes WHERE id = ?", (spec_id,)
    ).fetchone()
    if status == Status.DONE.value:
        return [f"'{spec_id}' is DONE: its work is on its target"]
    return [
        *_on_target(conn, spec_id, src, branches),
        *_held(conn, src),
        *_open_decisions(conn, src),
        *_hot_edges(conn, src),
    ]


def _refusal(spec_id: str, blockers: list[str]) -> OperationError:
    return OperationError(f"'{spec_id}' cannot be deleted: {'; '.join(blockers)}", 409)


def delete_blockers(root: Path, spec_id: str) -> list[str]:
    """Why `spec_id` cannot be deleted now, one line each; empty when it can."""
    if (home := _home(root, spec_id)) is None:
        return [f"spec '{spec_id}' is in neither the hot nor the archive store"]
    branches = ConfigStore(root).project()
    with DatabaseManager(root / ".taskmanager") as db, stores.subtree(db, spec_id, home[0]) as conn:
        return _blockers(conn, spec_id, home[0], branches)


def delete_spec(root: Path, spec_id: str, by: str, why: str) -> None:
    """Moves `spec_id` with its subtree and history into `deleted.db`. A delete that stopped part
    way is finished by running it again, and keeps the first run's log row."""
    if (home := _home(root, spec_id)) is None:
        raise OperationError(f"spec '{spec_id}' is in neither the hot nor the archive store", 404)
    src, kind = home
    if kind != NodeKind.SPEC.value:
        raise OperationError(f"'{spec_id}' is a {kind}: only a spec is deleted", 400)
    if blockers := delete_blockers(root, spec_id):
        raise _refusal(spec_id, blockers)
    branches = ConfigStore(root).project()

    def check(conn: sqlite3.Connection) -> None:
        if blockers := _blockers(conn, spec_id, src, branches):
            raise _refusal(spec_id, blockers)

    def copied(conn: sqlite3.Connection) -> None:
        at = to_db_timestamp(datetime.now(tz=UTC))
        logged = conn.execute(
            "INSERT INTO deleted.deletions (spec_id, from_store, deleted_at, by, why) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (spec_id) DO NOTHING",
            (spec_id, src.name, at, by, why),
        ).rowcount
        if logged:
            _record(
                conn, Store.deleted, at, by, DELETE_COMMAND, spec_id, {"from": src.name, "why": why}
            )

    stores.move(root, spec_id, src, Store.deleted, check=check, copied=copied)


def _record(
    conn: sqlite3.Connection,
    store: Store,
    at: str,
    by: str,
    command: str,
    spec_id: str,
    payload: dict[str, str],
) -> None:
    """A ledger row written on the move's own connection, in its transaction: the ledger's
    `append` writes after the commit and drops a row it fails to write."""
    conn.execute(
        f"INSERT INTO {store.ledger}.ledger_events "
        "(timestamp, actor_id, command, target_id, payload_json, diff_json) "
        "VALUES (?, ?, ?, ?, ?, '{}')",
        (at, by, command, spec_id, json.dumps(payload)),
    )


def undelete_spec(root: Path, spec_id: str, by: str) -> None:
    """Moves `spec_id` back to the store it was deleted from. An undelete that stopped part way
    is finished by running it again; the log row goes with the spec's last rows."""
    for cold in COLD:
        stores.ensure(root, cold)
    with closing(sqlite3.connect(stores.path(root, Store.deleted))) as conn:
        logged = conn.execute(
            "SELECT from_store, deleted_at FROM deletions WHERE spec_id = ?", (spec_id,)
        ).fetchone()
    if logged is None:
        raise OperationError(f"spec '{spec_id}' is not deleted", 404)
    dst, deleted_at = Store[logged[0]], parse_db_datetime(logged[1])

    def copied(conn: sqlite3.Connection) -> None:
        # A re-run finds the row its first copy wrote.
        recorded = conn.execute(
            f"SELECT timestamp FROM {dst.ledger}.ledger_events WHERE command = ? AND target_id = ?",
            (UNDELETE_COMMAND, spec_id),
        )
        if any(parse_db_datetime(at) >= deleted_at for (at,) in recorded):
            return
        at = to_db_timestamp(datetime.now(tz=UTC))
        _record(conn, dst, at, by, UNDELETE_COMMAND, spec_id, {"to": dst.name})

    def dropped(conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM deleted.deletions WHERE spec_id = ?", (spec_id,))

    stores.move(root, spec_id, Store.deleted, dst, copied=copied, dropped=dropped)


def deletions(root: Path) -> list[dict[str, str]]:
    """The deletion log, oldest first: each deleted spec, where it came from, when, by whom and
    why."""
    stores.ensure(root, Store.deleted)
    file = stores.path(root, Store.deleted)
    with closing(sqlite3.connect(f"file:{file}?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT d.spec_id, n.title, n.status, d.from_store, d.deleted_at, d.by, d.why "
            "FROM deletions d JOIN nodes n ON n.id = d.spec_id ORDER BY d.deleted_at, d.spec_id"
        ).fetchall()
    keys = ("id", "title", "status", "from", "deleted_at", "by", "why")
    return [dict(zip(keys, row, strict=True)) for row in rows]
