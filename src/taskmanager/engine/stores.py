"""The stores a spec's records live in, the hot databases and a cold store beside them, and the one
move that carries a spec with its whole subtree, its edges and its history from one to another.

An edge whose two ends sit in one store is a row of that store's `node_relations`. An edge whose
ends sit in two stores is a row of the `external_relations` of each cold store holding an end:
`state.db` holds none, since its foreign keys refuse a row naming a node it does not hold."""

import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Final

from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.schema import LEDGER_SCHEMA_SQL
from taskmanager.engine.operations import OperationError


class Store(Enum):
    """A store's schema names on the move's connection, its state then its ledger, and its file
    under `.taskmanager`. The hot ledger is `audit.db`; a cold store keeps both in one file."""

    hot = ("main", "audit", "state.db")
    archive = ("archive", "archive", "archive.db")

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
_IN_LEDGER: Final = (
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
        conn.executescript(LEDGER_SCHEMA_SQL + _EXTERNAL_RELATIONS_SQL)
    finally:
        conn.close()
    os.replace(staged, target)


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


def _ledgers(src: Store, dst: Store) -> tuple[str, ...]:
    """The ledgers the subtree's rows leave: the source's, and the hot one, which keeps a cold
    node's `<node>:<section>` rows written before a move carried them."""
    held = (src.ledger, Store.hot.ledger)
    return tuple(dict.fromkeys(name for name in held if name != dst.ledger))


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
        append_into(conn, ledger, dst.ledger, "ledger_events", _IN_LEDGER)
    if dst is Store.hot:
        _reindex(conn)


def _drop_ledger(conn: sqlite3.Connection, src: Store, dst: Store) -> None:
    for ledger in _ledgers(src, dst):
        conn.execute(f"DELETE FROM {ledger}.ledger_events WHERE {_IN_LEDGER}")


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


# Each commits alone, and the spec stays in the source until the last.
_STEPS: Final = (_copy, _drop_ledger, _drop_state)


def copy(root: Path, spec_id: str, src: Store, dst: Store) -> None:
    """The move's first commit alone: the spec is in both stores, `src` still the one read."""
    with (
        DatabaseManager(root / ".taskmanager") as db,
        subtree(db, spec_id, src) as conn,
        db.spec_transaction(),
    ):
        _copy(conn, src, dst)


def move(root: Path, spec_id: str, src: Store, dst: Store) -> None:
    """Carries `spec_id`'s subtree, its edges and its ledger rows from `src` to `dst`. A run that
    stops after any commit is finished by running the move again."""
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
        for step in _STEPS:
            with db.spec_transaction():
                step(conn, src, dst)
