"""The stores a spec's records live in, the hot databases and the cold stores beside them (the
archive and the deleted store), and the one move that carries a spec with its whole subtree, its
edges and its history from one to another.

An edge whose two ends sit in one store is a row of that store's `node_relations`. An edge whose
ends sit in two stores is a row of the `external_relations` of each cold store holding an end:
`state.db` holds none, since its foreign keys refuse a row naming a node it does not hold."""

import os
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager, StateConnection
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import (
    LEDGER_SCHEMA_SQL,
    OwedMove,
    claude_ids_as_tiers_in_nodes,
    job_step_case,
    merge_words_in_ledger,
    move_owed,
    owed_moves,
    phases_in_merge_words,
    record_owed_moves,
)
from taskmanager.engine.operations import OperationError


class Store(Enum):
    """A store's schema names on the move's connection, its state then its ledger, and its file
    under `.taskmanager`. The hot ledger is `audit.db`; a cold store keeps both in one file."""

    hot = ("main", "audit", "state.db")
    archive = ("archive", "archive", "archive.db")
    deleted = ("deleted", "deleted", "deleted.db")

    def __init__(self, state: str, ledger: str, file: str) -> None:
        self.state = state
        self.ledger = ledger
        self.file = file


COLD: Final = tuple(store for store in Store if store is not Store.hot)

# A table is copied after the one it references.
SUBTREE_TABLES: Final = (
    ("nodes", "id"),
    ("node_sections", "node_id"),
    ("node_verifications", "node_id"),
    ("node_conditions", "node_id"),
    ("node_findings", "node_id"),
    ("node_notes", "node_id"),
    ("verification_results", "node_id"),
    ("jobs", "node_id"),
)
AUTO_ID_TABLES: Final = frozenset({"node_verifications", "verification_results"})
IN_SUBTREE: Final = "(SELECT id FROM temp.subtree)"
_CROSSING: Final = f"(source_id IN {IN_SUBTREE}) <> (target_id IN {IN_SUBTREE})"
_TOUCHING: Final = f"(source_id IN {IN_SUBTREE} OR target_id IN {IN_SUBTREE})"
_OTHER_END: Final = f"IIF(source_id IN {IN_SUBTREE}, target_id, source_id)"
# A node's own rows and its `<node>:<section>` rows.
IN_LEDGER: Final = (
    f"(target_id IN {IN_SUBTREE} "
    f"OR substr(target_id, 1, instr(target_id, ':') - 1) IN {IN_SUBTREE})"
)
_RELATION_COLUMNS: Final = "source_id, target_id, relation_type, metadata_json, stage"
_EXTERNAL_RELATIONS_SQL: Final = """
CREATE TABLE IF NOT EXISTS external_relations (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'merge')),
    PRIMARY KEY (source_id, target_id, relation_type)
);
"""
# Where each deleted spec came from, and who deleted it and why. A table, never only ledger rows:
# the ledger drops a row it fails to write, and undelete reads this back.
_DELETIONS_SQL: Final = """
CREATE TABLE IF NOT EXISTS deletions (
    spec_id TEXT PRIMARY KEY,
    from_store TEXT NOT NULL CHECK (from_store IN ('hot', 'archive')),
    deleted_at TEXT NOT NULL,
    by TEXT NOT NULL,
    why TEXT NOT NULL
);
"""
_OWN_TABLES: Final[Mapping[Store, str]] = MappingProxyType({Store.deleted: _DELETIONS_SQL})
_AS_IS: Final[Mapping[str, str]] = MappingProxyType({})


def path(root: Path, store: Store) -> Path:
    return root / ".taskmanager" / store.file


def ensure(root: Path, store: Store) -> None:
    """Creates a cold store's file, at the state and ledger schemas, when it is absent; `tm init`
    makes the hot one."""
    target = path(root, store)
    if target.exists():
        return
    # Built beside the target and renamed, so a reader never opens a half-made file.
    staged = target.with_name(f"{target.name}.tmp")
    staged.unlink(missing_ok=True)
    conn = sqlite3.connect(staged)
    try:
        state_registry.create(conn)
        conn.commit()
        conn.executescript(LEDGER_SCHEMA_SQL + _EXTERNAL_RELATIONS_SQL + _OWN_TABLES.get(store, ""))
    finally:
        conn.close()
    os.replace(staged, target)


def cold_repo(root: Path, store: Store) -> NodeRepository:
    """A cold store's nodes, read-only, its file made first when absent; `tm db migrate` keeps
    it at state.db's schema."""
    ensure(root, store)
    db = DatabaseManager(root / ".taskmanager")
    db.state_db = db.ledger_db = path(root, store)
    with db.get_state_connection() as conn:
        conn.execute("PRAGMA query_only = ON")
    return NodeRepository(db)


def deleted_repo(root: Path) -> NodeRepository:
    return cold_repo(root, Store.deleted)


def stored(file: Path, node_id: str) -> tuple[str, str] | None:
    """The kind and creation time of `node_id` in the database at `file`, None when absent."""
    with closing(sqlite3.connect(f"file:{file}?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT kind, created_at FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return None if row is None else (row[0], row[1])


def owner_in(root: Path, node_id: str) -> tuple[Store, str] | None:
    """The cold store holding `node_id` and the top node of the tree there that holds it (the
    spec it belongs to); None when neither cold store holds it."""
    for store in COLD:
        file = path(root, store)
        if not file.exists() or stored(file, node_id) is None:
            continue
        top, seen = node_id, {node_id}
        with closing(sqlite3.connect(f"file:{file}?mode=ro", uri=True)) as conn:
            while parent := conn.execute(
                "SELECT source_id FROM node_relations WHERE target_id = ? "
                "AND relation_type IN ('contains', 'depends_on') ORDER BY relation_type LIMIT 1",
                (top,),
            ).fetchone():
                if parent[0] in seen:
                    break
                top = parent[0]
                seen.add(top)
        return store, top
    return None


def _fill(conn: sqlite3.Connection, spec_id: str, store: Store) -> None:
    """`temp.subtree` as `store` holds `spec_id`'s subtree now."""
    conn.execute("DELETE FROM temp.subtree")
    conn.execute(
        f"""
        WITH RECURSIVE tree(id) AS (
            SELECT id FROM {store.state}.nodes WHERE id = ?
            UNION
            SELECT r.target_id FROM {store.state}.node_relations r
            JOIN tree ON r.source_id = tree.id WHERE r.relation_type = 'contains'
        )
        INSERT INTO temp.subtree SELECT id FROM tree
        """,
        (spec_id,),
    )
    blocked_only_here = conn.execute(
        f"""
        SELECT DISTINCT r.target_id FROM {store.state}.node_relations r
        JOIN {store.state}.nodes d ON d.id = r.target_id AND d.kind = 'decision'
        WHERE r.relation_type = 'depends_on' AND r.source_id IN {IN_SUBTREE}
        AND NOT EXISTS (
            SELECT 1 FROM {store.state}.node_relations o
            WHERE o.target_id = r.target_id AND o.relation_type = 'depends_on'
            AND o.source_id NOT IN {IN_SUBTREE}
        )
        """
    ).fetchall()
    conn.executemany("INSERT OR IGNORE INTO temp.subtree VALUES (?)", blocked_only_here)


@contextmanager
def subtree(db: DatabaseManager, spec_id: str, store: Store) -> Iterator[sqlite3.Connection]:
    """The state connection with the hot ledger and every cold store attached and `temp.subtree`
    holding the ids of `spec_id`'s subtree as `store` holds them: the spec, everything it
    contains, and each decision that blocks only nodes among them."""
    root = db.dir.parent
    attached = [(Store.hot.ledger, db.ledger_db)]
    for cold in COLD:
        ensure(root, cold)
        attached.append((cold.state, path(root, cold)))
    with db.get_state_connection() as conn:
        for name, file in attached:
            conn.execute(f"ATTACH DATABASE ? AS {name}", (str(file),))
        try:
            conn.execute("CREATE TEMP TABLE subtree (id TEXT PRIMARY KEY)")
            _fill(conn, spec_id, store)
            conn.commit()
            yield conn
        finally:
            conn.execute("DROP TABLE IF EXISTS temp.subtree")
            for name, _ in attached:
                conn.execute(f"DETACH DATABASE {name}")


def _shared_columns(conn: sqlite3.Connection, src: str, dst: str, table: str) -> list[str]:
    """`table`'s columns both schemas hold: an archive written at an older schema lacks the ones
    added since, which take their defaults."""
    held = {row[1] for row in conn.execute(f"PRAGMA {src}.table_info({table})")}
    return [row[1] for row in conn.execute(f"PRAGMA {dst}.table_info({table})") if row[1] in held]


def replace_into(
    conn: sqlite3.Connection,
    src: str,
    dst: str,
    table: str,
    where: str,
    *,
    renamed: Mapping[str, str] = _AS_IS,
    added: Mapping[str, str] = _AS_IS,
) -> None:
    """The rows of `src.table` matching `where`, replacing those `dst.table` holds under the same
    key. `renamed` reads a shared column through an expression; `added` fills a column `src`
    lacks from one."""
    columns = _shared_columns(conn, src, dst, table)
    names = ", ".join([*columns, *added])
    selected = ", ".join([*(renamed.get(c, c) for c in columns), *added.values()])
    conn.execute(
        f"INSERT OR REPLACE INTO {dst}.{table} ({names}) "
        f"SELECT {selected} FROM {src}.{table} WHERE {where}"
    )


def append_into(conn: sqlite3.Connection, src: str, dst: str, table: str, where: str) -> None:
    """Rows of a table keyed by AUTOINCREMENT, which numbers each store on its own: the id stays
    behind, and a row whose other columns the destination holds already is not copied twice."""
    columns = _shared_columns(conn, src, dst, table)
    columns.remove("id")
    held = " AND ".join(f"d.{c} IS s.{c}" for c in columns)
    names = ", ".join(columns)
    conn.execute(
        f"INSERT INTO {dst}.{table} ({names}) "
        f"SELECT {names} FROM {src}.{table} s WHERE ({where}) "
        f"AND NOT EXISTS (SELECT 1 FROM {dst}.{table} d WHERE {held}) ORDER BY s.id"
    )


def _place_crossing(conn: sqlite3.Connection, src: Store, dst: Store) -> None:
    """Each edge with one end in the subtree, where it sits once the subtree is in `dst`."""
    crossing = " UNION ".join(
        [f"SELECT {_RELATION_COLUMNS} FROM {src.state}.node_relations WHERE {_CROSSING}"]
        + [
            f"SELECT {_RELATION_COLUMNS} FROM {cold.state}.external_relations WHERE {_CROSSING}"
            for cold in COLD
        ]
    )
    joined = f"{_OTHER_END} IN (SELECT id FROM {dst.state}.nodes)"
    conn.execute(
        f"INSERT OR REPLACE INTO {dst.state}.node_relations ({_RELATION_COLUMNS}) "
        f"SELECT {_RELATION_COLUMNS} FROM ({crossing}) WHERE {joined}"
    )
    if dst is not Store.hot:
        conn.execute(
            f"INSERT OR REPLACE INTO {dst.state}.external_relations ({_RELATION_COLUMNS}) "
            f"SELECT {_RELATION_COLUMNS} FROM ({crossing}) WHERE NOT {joined}"
        )


def _reindex(conn: sqlite3.Connection) -> None:
    """Full-text rows for the restored nodes, as `save_node` keeps them; their embeddings come
    back with the next index run."""
    conn.execute(f"DELETE FROM main.nodes_fts WHERE node_id IN {IN_SUBTREE}")
    conn.execute(
        f"""
        INSERT INTO main.nodes_fts (rowid, node_id, title, frontmatter_text, content_text)
        SELECT n.rowid, n.id, n.title, n.frontmatter_json, COALESCE((
            SELECT GROUP_CONCAT(content, ' ') FROM (
                SELECT content FROM main.node_sections WHERE node_id = n.id ORDER BY ordinal
            )
        ), '')
        FROM main.nodes n WHERE n.id IN {IN_SUBTREE}
        """
    )


def _copy(conn: sqlite3.Connection, src: Store, dst: Store) -> None:
    """The subtree's rows, edges and ledger rows into `dst`. A replace keyed by the rows' own ids,
    so running it again leaves each row once."""
    for table, key in SUBTREE_TABLES:
        copy_rows = append_into if table in AUTO_ID_TABLES else replace_into
        copy_rows(conn, src.state, dst.state, table, f"{key} IN {IN_SUBTREE}")
    inside = f"source_id IN {IN_SUBTREE} AND target_id IN {IN_SUBTREE}"
    replace_into(conn, src.state, dst.state, "node_relations", inside)
    _place_crossing(conn, src, dst)
    for ledger in _ledgers(src, dst):
        append_into(conn, ledger, dst.ledger, "ledger_events", IN_LEDGER)
    if dst is Store.hot:
        _reindex(conn)


def _ledgers(src: Store, dst: Store) -> tuple[str, ...]:
    """The ledgers the subtree's rows leave: the source's, and between two cold stores the hot
    one too, which still holds the `<node>:<section>` rows an archive written before they moved
    left behind."""
    if Store.hot in (src, dst):
        return (src.ledger,)
    return (src.ledger, Store.hot.ledger)


def _drop_ledger(conn: sqlite3.Connection, src: Store, dst: Store) -> None:
    for ledger in _ledgers(src, dst):
        conn.execute(f"DELETE FROM {ledger}.ledger_events WHERE {IN_LEDGER}")


def _drop_state(conn: sqlite3.Connection, src: Store, dst: Store) -> None:
    if src is Store.hot:
        # A lapsed lease holds nothing, and its file locks go with it.
        held = [("nodes_fts", "node_id"), ("index_state", "node_id"), ("leases", "task_id")]
        held += [
            (name, "node_id")
            for (name,) in conn.execute(
                "SELECT name FROM main.sqlite_master WHERE name = 'vec_nodes'"
            )
        ]
        for table, key in held:
            conn.execute(f"DELETE FROM main.{table} WHERE {key} IN {IN_SUBTREE}")
    else:
        # An edge between the subtree and a node it leaves behind waits for both to share a store.
        conn.execute(
            f"INSERT OR REPLACE INTO {src.state}.external_relations ({_RELATION_COLUMNS}) "
            f"SELECT {_RELATION_COLUMNS} FROM {src.state}.node_relations WHERE {_CROSSING}"
        )
    # Every table below `nodes` cascades from it.
    conn.execute(f"DELETE FROM {src.state}.nodes WHERE id IN {IN_SUBTREE}")
    for cold in COLD:
        nodes = f"(SELECT id FROM {cold.state}.nodes)"
        conn.execute(
            f"DELETE FROM {cold.state}.external_relations WHERE {_TOUCHING} "
            f"AND (source_id IN {nodes}) = (target_id IN {nodes})"
        )


def _arrived(conn: sqlite3.Connection, dst: Store) -> bool:
    """A node of the subtree `dst` lacks, added beneath it after the copy."""
    found = conn.execute(
        f"SELECT 1 FROM temp.subtree WHERE id NOT IN (SELECT id FROM {dst.state}.nodes) LIMIT 1"
    )
    return found.fetchone() is not None


# Each commits alone, and the spec stays in the source until the last.
_STEPS: Final = (_copy, _drop_ledger, _drop_state)

Hook = Callable[[sqlite3.Connection], None]


def _skip(conn: sqlite3.Connection) -> None:
    pass


def copy(root: Path, spec_id: str, src: Store, dst: Store) -> None:
    """The move's first commit alone: the spec is in both stores, `src` still the one read."""
    with (
        DatabaseManager(root / ".taskmanager") as db,
        subtree(db, spec_id, src) as conn,
        db.spec_transaction(),
    ):
        _copy(conn, src, dst)


def _refuse_elsewhere(conn: sqlite3.Connection, spec_id: str, src: Store, dst: Store) -> None:
    """Under the write lock: another move of the same spec started first, or finished."""
    for store in Store:
        if store in (src, dst):
            continue
        if conn.execute(f"SELECT 1 FROM {store.state}.nodes WHERE id = ?", (spec_id,)).fetchone():
            raise OperationError(f"'{spec_id}' is being moved to {store.name}", 409)
    if not conn.execute(f"SELECT 1 FROM {src.state}.nodes WHERE id = ?", (spec_id,)).fetchone():
        raise OperationError(f"spec '{spec_id}' not found", 404)


def move(
    root: Path,
    spec_id: str,
    src: Store,
    dst: Store,
    *,
    check: Hook = _skip,
    copied: Hook = _skip,
    dropped: Hook = _skip,
) -> None:
    """Carries `spec_id`'s subtree, its edges and its ledger rows from `src` to `dst`. A run that
    stops after any commit is finished by running the move again. `check` refuses inside the
    first transaction, under the write lock, before anything is copied; `copied` writes in that
    transaction after the copy, and `dropped` in the last one, after the source's rows go.

    Each transaction reads the subtree again under the write lock, so `check` sees a node added
    beneath it before the first, and a later one carries a node added since through every step
    it missed."""
    with DatabaseManager(root / ".taskmanager") as db, subtree(db, spec_id, src) as conn:
        held, there = (
            conn.execute(
                f"SELECT created_at FROM {store.state}.nodes WHERE id = ?", (spec_id,)
            ).fetchall()
            for store in (src, dst)
        )
        if there and there != held:
            raise OperationError(
                f"'{spec_id}' names a different spec in the destination: nothing was moved", 409
            )
        last = len(_STEPS) - 1
        for index, step in enumerate(_STEPS):
            with db.spec_transaction():
                _fill(conn, spec_id, src)
                if index == 0:
                    _refuse_elsewhere(conn, spec_id, src, dst)
                    check(conn)
                elif _arrived(conn, dst):
                    for missed in _STEPS[:index]:
                        missed(conn, src, dst)
                step(conn, src, dst)
                if index == 0:
                    copied(conn)
                if index == last:
                    dropped(conn)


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
    replace_into(conn, "incoming", "main", table, where, renamed=renamed, added=added)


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


def merge_into(root: Path, incoming: Path, store: Store, *, claude_ids: bool = False) -> list[str]:
    """Adds every spec of the cold store at `incoming` to this estate's `store`; what it holds
    already stays. `claude_ids` says `incoming` predates tiers, so the Claude ids its nodes hold
    are tiers. Returns one line for each kind of record it changed or left behind."""
    ensure(root, store)
    with closing(sqlite3.connect(path(root, store), factory=StateConnection)) as conn:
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
                    append_into(conn, "incoming", "main", table, where)
                else:
                    _restore_into(conn, table, where)
            ends = f"source_id IN {IN_SUBTREE} AND target_id IN {IN_SUBTREE}"
            _restore_into(conn, "node_relations", ends)
            _restore_into(conn, "external_relations", "1")
            if store is Store.deleted:
                replace_into(conn, "incoming", "main", "deletions", "1")
            _phases_in_merge_words(conn)
            # As the state migration moves a stored one; an archived node is history, so no
            # decision follows.
            move_owed(conn, moved)
            append_into(conn, "incoming", "main", "ledger_events", IN_LEDGER)
            merge_words_in_ledger(conn, f"main.ledger_events WHERE {IN_LEDGER}")
            record_owed_moves(conn, moved)
            if claude_ids:
                claude_ids_as_tiers_in_nodes(conn, f"main.nodes WHERE id IN {IN_SUBTREE}")
            return _retired_in(conn)
