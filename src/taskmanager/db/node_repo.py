import json
from collections.abc import Collection, Generator
from contextlib import contextmanager
from typing import Any

from taskmanager.core.enums import (
    NodeKind,
    RelationType,
    TransferMode,
    VerificationType,
)
from taskmanager.core.models import (
    Condition,
    Finding,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
    Note,
)
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import (
    ConditionStage,
    DecisionStatus,
    FindingSource,
    FindingState,
    Ruling,
    Severity,
    Status,
)
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.schema import MIGRATED_PROOF
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp

_NODE_COLUMNS = (
    "id, kind, title, status, priority, ordinal, target_repo, acceptable_models, "
    "frontmatter_json, claimed_from, review, fix, merge, outcome, verdict, fix_for, "
    "review_cycles, merge_attempts, step_failures, branch, requires, land_order, "
    "created_at, updated_at, on_target, investigations, resume_at, fix_disputed"
)


# Every column an existing row's save replaces; `created_at` is kept from the first save.
_UPDATED_COLUMNS = (
    "kind",
    "title",
    "status",
    "priority",
    "ordinal",
    "target_repo",
    "acceptable_models",
    "frontmatter_json",
    "claimed_from",
    "review",
    "fix",
    "merge",
    "outcome",
    "verdict",
    "fix_for",
    "review_cycles",
    "merge_attempts",
    "step_failures",
    "branch",
    "requires",
    "land_order",
    "updated_at",
    "on_target",
    "investigations",
    "resume_at",
    "fix_disputed",
)
# The node's position in the dispatch cycle, which only the lifecycle's writers move.
_CYCLE_COLUMNS = frozenset(
    {
        "status",
        "claimed_from",
        "outcome",
        "verdict",
        "fix_for",
        "review_cycles",
        "merge_attempts",
        "step_failures",
        "on_target",
        "investigations",
        "resume_at",
        "fix_disputed",
    }
)
# A `test_command` or `codegraph_query` puts a label or a query in `target_path`, not a path, so
# only these verification types name a file a claim locks.
_PATHY_VERIFICATIONS = frozenset(
    {
        VerificationType.FILE_EXISTS,
        VerificationType.FILE_ABSENT,
        VerificationType.FILE_CONTAINS,
        VerificationType.SYMBOL_SIGNATURE,
        VerificationType.AST_EXPORT,
    }
)


def declared_files_of(node: Node | None, verifications: list[NodeVerification]) -> list[str]:
    """The paths `node`'s claim locks, from data already in hand: no query of its own, so a bulk
    reader (`GraphData`) and `NodeRepository.declared_files` compute the same thing from the same
    rule."""
    files = [
        v.target_path
        for v in verifications
        if v.verification_type in _PATHY_VERIFICATIONS and v.target_path
    ]
    declared = (
        (node.frontmatter.get("declared_files") or node.frontmatter.get("files")) if node else None
    )
    if isinstance(declared, list):
        files.extend(str(f) for f in declared)
    elif isinstance(declared, str):
        files.append(declared)
    return list(dict.fromkeys(files))


def locked_key(repo: str | None, path: str) -> str:
    """The lock key for `path` as declared by a node targeting `repo`: every lock and every
    disjointness check keys on this, so two repositories' same-named files (pyproject.toml,
    uv.lock) never collide. A node with no target_repo keys on the empty repository."""
    return f"{repo or ''}:{path}"


def is_locked_path(path: str, unlocked: Collection[str]) -> bool:
    """False for a file its repository's `unlocked_files` names: no claim locks it and no batch
    keeps it disjoint."""
    return path.rsplit("/", 1)[-1] not in unlocked


class NodeRepository:
    def __init__(self, db_mgr: DatabaseManager) -> None:
        self.db = db_mgr

    @contextmanager
    def transaction(self) -> Generator[None]:
        """A run of several writes below lands as one commit or none: `save_node`,
        `save_section`, `add_relation` and the rest keep committing on their own outside this
        scope, but inside it they share the one commit (or rollback) `spec_transaction()` does
        at the end."""
        with self.db.spec_transaction():
            yield

    def save_node(self, node: Node, keep_cycle: bool = False) -> None:
        """Inserts or replaces `node`. With `keep_cycle`, an existing row keeps its stored
        position in the cycle: a writer that edits other fields from a node it read earlier
        cannot put back a status a claim has moved since."""
        # The validated copy is the one stored: `on_target` and `resume_at` follow the status
        # written.
        node = node.checked()
        updated = [c for c in _UPDATED_COLUMNS if not (keep_cycle and c in _CYCLE_COLUMNS)]
        assignments = ",\n".join(f"{c}=excluded.{c}" for c in updated)
        with self.db.get_state_connection() as conn:
            conn.execute(
                f"""
                INSERT INTO nodes ({_NODE_COLUMNS})
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET {assignments};
                """,
                (
                    node.id,
                    node.kind.value,
                    node.title,
                    node.status.value,
                    node.priority,
                    node.ordinal,
                    node.target_repo,
                    json.dumps(node.acceptable_models),
                    json.dumps(node.frontmatter),
                    node.claimed_from.value if node.claimed_from else None,
                    int(node.review),
                    int(node.fix),
                    node.merge.value,
                    node.outcome.value if node.outcome else None,
                    node.verdict,
                    node.fix_for.value if node.fix_for else None,
                    node.review_cycles,
                    node.merge_attempts,
                    node.step_failures,
                    node.branch,
                    json.dumps(node.requires),
                    json.dumps(node.land_order),
                    to_db_timestamp(node.created_at),
                    to_db_timestamp(node.updated_at),
                    int(node.on_target),
                    node.investigations,
                    node.resume_at.value if node.resume_at else None,
                    int(node.fix_disputed),
                ),
            )
            cursor = conn.execute(
                """
                UPDATE nodes_fts
                SET title = ?, frontmatter_text = ?
                WHERE node_id = ?;
                """,
                (node.title, json.dumps(node.frontmatter), node.id),
            )
            if cursor.rowcount == 0:
                rowid_row = conn.execute(
                    "SELECT rowid FROM nodes WHERE id = ?", (node.id,)
                ).fetchone()
                rowid = rowid_row[0] if rowid_row else None
                content_row = conn.execute(
                    """
                    SELECT COALESCE(GROUP_CONCAT(content, ' '), '')
                    FROM (SELECT content FROM node_sections WHERE node_id = ? ORDER BY ordinal ASC)
                    """,
                    (node.id,),
                ).fetchone()
                content_text = content_row[0] if content_row else ""
                conn.execute(
                    """
                    INSERT INTO nodes_fts (rowid, node_id, title, frontmatter_text, content_text)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (rowid, node.id, node.title, json.dumps(node.frontmatter), content_text),
                )
            self.db.spec_commit(conn)

    def get_node(self, node_id: str) -> Node | None:
        with self.db.get_state_connection() as conn:
            row = conn.execute(
                f"SELECT {_NODE_COLUMNS} FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            if not row:
                return None
            return self._row_to_node(row)

    def list_nodes(
        self, kind: NodeKind | None = None, status: Status | DecisionStatus | None = None
    ) -> list[Node]:
        query = f"SELECT {_NODE_COLUMNS} FROM nodes WHERE 1=1"
        params: list[str] = []
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind.value if hasattr(kind, "value") else str(kind))
        if status is not None:
            query += " AND status = ?"
            params.append(status.value if hasattr(status, "value") else str(status))
        query += " ORDER BY ordinal ASC, priority DESC, id ASC"
        with self.db.get_state_connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [self._row_to_node(r) for r in rows]

    def count_by_status(self, kind: NodeKind) -> dict[str, int]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM nodes WHERE kind = ? GROUP BY status",
                (kind.value,),
            ).fetchall()
            return dict(rows)

    def save_section(self, section: NodeSection) -> None:
        with self.db.get_state_connection() as conn:
            conn.execute(
                """
                INSERT INTO node_sections (node_id, section_key, ordinal, header, content)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id, section_key) DO UPDATE SET
                    ordinal=excluded.ordinal,
                    header=excluded.header,
                    content=excluded.content;
                """,
                (
                    section.node_id,
                    section.section_key,
                    section.ordinal,
                    section.header,
                    section.content,
                ),
            )
            cursor = conn.execute(
                """
                UPDATE nodes_fts SET content_text = (
                    SELECT COALESCE(GROUP_CONCAT(content, ' '), '')
                    FROM (SELECT content FROM node_sections WHERE node_id = ? ORDER BY ordinal ASC)
                ) WHERE node_id = ?;
                """,
                (section.node_id, section.node_id),
            )
            if cursor.rowcount == 0:
                node_row = conn.execute(
                    "SELECT rowid, title, frontmatter_json FROM nodes WHERE id = ?",
                    (section.node_id,),
                ).fetchone()
                if node_row:
                    rowid, title, fm = node_row
                    content_row = conn.execute(
                        """
                        SELECT COALESCE(GROUP_CONCAT(content, ' '), '')
                        FROM (SELECT content FROM node_sections WHERE node_id = ? ORDER BY ordinal ASC)
                        """,
                        (section.node_id,),
                    ).fetchone()
                    content_text = content_row[0] if content_row else ""
                    conn.execute(
                        """
                        INSERT INTO nodes_fts (rowid, node_id, title, frontmatter_text, content_text)
                        VALUES (?, ?, ?, ?, ?);
                        """,
                        (rowid, section.node_id, title, fm, content_text),
                    )
            self.db.spec_commit(conn)

    def get_section(self, node_id: str, section_key: str) -> NodeSection | None:
        with self.db.get_state_connection() as conn:
            row = conn.execute(
                """
                SELECT node_id, section_key, ordinal, header, content
                FROM node_sections
                WHERE node_id = ? AND section_key = ?
                """,
                (node_id, section_key),
            ).fetchone()
            if not row:
                return None
            return NodeSection(
                node_id=row[0],
                section_key=row[1],
                ordinal=row[2],
                header=row[3],
                content=row[4],
            )

    def remove_section(self, node_id: str, section_key: str) -> bool:
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM node_sections WHERE node_id = ? AND section_key = ?",
                (node_id, section_key),
            )
            if cursor.rowcount:
                conn.execute(
                    """
                    UPDATE nodes_fts SET content_text = (
                        SELECT COALESCE(GROUP_CONCAT(content, ' '), '')
                        FROM (SELECT content FROM node_sections WHERE node_id = ? ORDER BY ordinal ASC)
                    ) WHERE node_id = ?;
                    """,
                    (node_id, node_id),
                )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def get_all_sections(self, node_id: str) -> list[NodeSection]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                """
                SELECT node_id, section_key, ordinal, header, content
                FROM node_sections
                WHERE node_id = ?
                ORDER BY ordinal ASC
                """,
                (node_id,),
            ).fetchall()
            return [
                NodeSection(
                    node_id=r[0],
                    section_key=r[1],
                    ordinal=r[2],
                    header=r[3],
                    content=r[4],
                )
                for r in rows
            ]

    def add_relation(self, relation: NodeRelation) -> None:
        rel_type = (
            relation.relation_type.value
            if hasattr(relation.relation_type, "value")
            else str(relation.relation_type)
        )
        with self.db.get_state_connection() as conn:
            conn.execute(
                """
                INSERT INTO node_relations (
                    source_id, target_id, relation_type, metadata_json, stage
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_id, target_id, relation_type) DO UPDATE SET
                    metadata_json=excluded.metadata_json, stage=excluded.stage;
                """,
                (
                    relation.source_id,
                    relation.target_id,
                    rel_type,
                    json.dumps(relation.metadata),
                    relation.stage.value,
                ),
            )
            self.db.spec_commit(conn)

    def get_children(self, parent_id: str) -> list[str]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                """
                SELECT r.target_id
                FROM node_relations r
                JOIN nodes n ON r.target_id = n.id
                WHERE r.source_id = ? AND r.relation_type = ?
                ORDER BY n.ordinal ASC, n.priority DESC, n.id ASC
                """,
                (parent_id, RelationType.CONTAINS.value),
            ).fetchall()
            return [r[0] for r in rows]

    def get_parent_ids(self, node_id: str) -> list[str]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                """
                SELECT r.source_id
                FROM node_relations r
                WHERE r.target_id = ? AND r.relation_type = ?
                ORDER BY r.rowid ASC
                """,
                (node_id, RelationType.CONTAINS.value),
            ).fetchall()
            return [r[0] for r in rows]

    def get_ancestor_of_kind(self, node_id: str, kind: NodeKind) -> str | None:
        """The nearest CONTAINS ancestor of the given kind, walking through any number of
        intermediate parents -- `add_plan` never checks that its `--spec` argument is a spec, so
        a plan can nest under another plan and the spec is further up than the direct parent.
        None once the chain runs out or (a corrupt CONTAINS cycle) repeats a node."""
        visited: set[str] = set()
        current = node_id
        while True:
            parents = self.get_parent_ids(current)
            if not parents:
                return None
            parent = parents[0]
            if parent in visited:
                return None
            visited.add(parent)
            node = self.get_node(parent)
            if node is not None and node.kind == kind:
                return parent
            current = parent

    def remove_relation(self, source_id: str, target_id: str, relation_type: RelationType) -> None:
        with self.db.get_state_connection() as conn:
            conn.execute(
                "DELETE FROM node_relations WHERE source_id = ? AND target_id = ? "
                "AND relation_type = ?",
                (source_id, target_id, relation_type.value),
            )
            self.db.spec_commit(conn)

    def relations(self, relation_type: RelationType) -> list[tuple[str, str]]:
        """Every (source, target) pair of one relation type, in insertion order."""
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT source_id, target_id FROM node_relations WHERE relation_type = ? "
                "ORDER BY rowid ASC",
                (relation_type.value,),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def get_dependencies(self, node_id: str) -> list[str]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT target_id FROM node_relations WHERE source_id = ? AND relation_type = ? ORDER BY rowid ASC",
                (node_id, RelationType.DEPENDS_ON.value),
            ).fetchall()
            return [r[0] for r in rows]

    def landing_dependencies(self, node_id: str) -> list[str]:
        """The dependencies of `node_id` that hold only its landing."""
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT target_id FROM node_relations WHERE source_id = ? AND relation_type = ? "
                "AND stage = ? ORDER BY rowid ASC",
                (node_id, RelationType.DEPENDS_ON.value, ConditionStage.LANDING.value),
            ).fetchall()
            return [r[0] for r in rows]

    def landing_blocked(self, node_id: str) -> list[str]:
        """The nodes whose landing alone waits on `node_id`."""
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT source_id FROM node_relations WHERE target_id = ? AND relation_type = ? "
                "AND stage = ? ORDER BY rowid ASC",
                (node_id, RelationType.DEPENDS_ON.value, ConditionStage.LANDING.value),
            ).fetchall()
            return [r[0] for r in rows]

    def get_blocked_by(self, node_id: str) -> list[str]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT source_id FROM node_relations WHERE target_id = ? AND relation_type = ? ORDER BY rowid ASC",
                (node_id, RelationType.DEPENDS_ON.value),
            ).fetchall()
            return [r[0] for r in rows]

    def transfer_blocks(
        self,
        old_id: str,
        new_id: str,
        transfer_mode: TransferMode | str,
        custom_ids: list[str] | None = None,
    ) -> None:
        mode = (
            TransferMode(transfer_mode.lower()) if isinstance(transfer_mode, str) else transfer_mode
        )
        dep_val = RelationType.DEPENDS_ON.value
        with self.db.get_state_connection() as conn:
            if mode == TransferMode.ALL:
                conn.execute(
                    "UPDATE OR IGNORE node_relations SET target_id = ? WHERE target_id = ? AND relation_type = ?",
                    (new_id, old_id, dep_val),
                )
                conn.execute(
                    "DELETE FROM node_relations WHERE target_id = ? AND relation_type = ?",
                    (old_id, dep_val),
                )
            elif mode == TransferMode.NONE:
                pass
            elif mode == TransferMode.CUSTOM and custom_ids:
                placeholders = ",".join("?" for _ in custom_ids)
                conn.execute(
                    f"UPDATE OR IGNORE node_relations SET target_id = ? WHERE target_id = ? AND relation_type = ? AND source_id IN ({placeholders})",
                    (new_id, old_id, dep_val, *custom_ids),
                )
                conn.execute(
                    f"DELETE FROM node_relations WHERE target_id = ? AND relation_type = ? AND source_id IN ({placeholders})",
                    (old_id, dep_val, *custom_ids),
                )
            self.db.spec_commit(conn)

    def add_verification(self, ver: NodeVerification) -> None:
        vtype = (
            ver.verification_type.value
            if hasattr(ver.verification_type, "value")
            else str(ver.verification_type)
        )
        with self.db.get_state_connection() as conn:
            if ver.id is not None:
                conn.execute(
                    """
                    INSERT INTO node_verifications (
                        id, node_id, verification_type, target_path,
                        expected_pattern, codegraph_query_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        node_id=excluded.node_id,
                        verification_type=excluded.verification_type,
                        target_path=excluded.target_path,
                        expected_pattern=excluded.expected_pattern,
                        codegraph_query_json=excluded.codegraph_query_json;
                    """,
                    (
                        ver.id,
                        ver.node_id,
                        vtype,
                        ver.target_path,
                        ver.expected_pattern,
                        ver.codegraph_query_json,
                    ),
                )
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO node_verifications (
                        node_id, verification_type, target_path,
                        expected_pattern, codegraph_query_json
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        ver.node_id,
                        vtype,
                        ver.target_path,
                        ver.expected_pattern,
                        ver.codegraph_query_json,
                    ),
                )
                ver.id = cursor.lastrowid if cursor.rowcount else None
            self.db.spec_commit(conn)

    def declared_files(self, task_id: str) -> list[str]:
        """The paths a task claims, which is what its lease locks and what `next` filters on."""
        return declared_files_of(self.get_node(task_id), self.get_verifications(task_id))

    def remove_verification(self, node_id: str, verification_id: int) -> bool:
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM node_verifications WHERE node_id = ? AND id = ?",
                (node_id, verification_id),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def clear_verifications(self, node_id: str) -> None:
        with self.db.get_state_connection() as conn:
            conn.execute("DELETE FROM node_verifications WHERE node_id = ?", (node_id,))
            self.db.spec_commit(conn)

    def get_verifications(self, node_id: str) -> list[NodeVerification]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, node_id, verification_type, target_path,
                       expected_pattern, codegraph_query_json
                FROM node_verifications
                WHERE node_id = ?
                ORDER BY id ASC
                """,
                (node_id,),
            ).fetchall()
            return [
                NodeVerification(
                    id=r[0],
                    node_id=r[1],
                    verification_type=VerificationType(r[2]),
                    target_path=r[3],
                    expected_pattern=r[4],
                    codegraph_query_json=r[5],
                )
                for r in rows
            ]

    @staticmethod
    def _row_to_node(row: tuple[Any, ...]) -> Node:
        return Node.model_validate(
            {
                "id": row[0],
                "kind": NodeKind(row[1]),
                "title": row[2],
                "status": row[3],
                "priority": row[4],
                "ordinal": row[5],
                "target_repo": row[6],
                "acceptable_models": json.loads(row[7]),
                "frontmatter": json.loads(row[8]),
                "claimed_from": row[9],
                "review": bool(row[10]),
                "fix": bool(row[11]),
                "merge": row[12],
                "outcome": row[13],
                "verdict": row[14],
                "fix_for": row[15],
                "review_cycles": row[16],
                "merge_attempts": row[17],
                "step_failures": row[18],
                "branch": row[19],
                "requires": json.loads(row[20]),
                "land_order": json.loads(row[21]),
                "created_at": parse_db_datetime(row[22]),
                "updated_at": parse_db_datetime(row[23]),
                "on_target": bool(row[24]),
                "investigations": row[25],
                "resume_at": row[26],
                "fix_disputed": bool(row[27]),
            }
        )

    def get_conditions(self, node_id: str) -> list[Condition]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                "SELECT node_id, idx, needs, command, stage FROM node_conditions "
                "WHERE node_id = ? ORDER BY idx ASC",
                (node_id,),
            ).fetchall()
        return [
            Condition(node_id=r[0], idx=r[1], needs=r[2], command=r[3], stage=ConditionStage(r[4]))
            for r in rows
        ]

    def add_condition(self, condition: Condition) -> Condition:
        with self.db.spec_transaction() as conn:
            (idx,) = conn.execute(
                "SELECT COALESCE(MAX(idx), 0) + 1 FROM node_conditions WHERE node_id = ?",
                (condition.node_id,),
            ).fetchone()
            conn.execute(
                "INSERT INTO node_conditions (node_id, idx, needs, command, stage) "
                "VALUES (?, ?, ?, ?, ?)",
                (condition.node_id, idx, condition.needs, condition.command, condition.stage.value),
            )
            self.db.spec_commit(conn)
        return condition.model_copy(update={"idx": idx})

    def remove_condition(self, node_id: str, idx: int) -> bool:
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM node_conditions WHERE node_id = ? AND idx = ?", (node_id, idx)
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def get_findings(self, node_id: str) -> list[Finding]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {FINDING_COLUMNS} FROM node_findings WHERE node_id = ? ORDER BY number",
                (node_id,),
            ).fetchall()
        return [row_to_finding(r) for r in rows]

    def add_finding(self, finding: Finding) -> Finding:
        with self.db.spec_transaction() as conn:
            (number,) = conn.execute(
                "SELECT COALESCE(MAX(number), 0) + 1 FROM node_findings WHERE node_id = ?",
                (finding.node_id,),
            ).fetchone()
            numbered = finding.model_copy(update={"number": number})
            _insert_finding(conn, numbered)
        return numbered

    def replace_findings(self, node_id: str, findings: list[Finding]) -> None:
        """`node_id`'s findings become `findings`, each keeping its number."""
        with self.db.spec_transaction() as conn:
            conn.execute("DELETE FROM node_findings WHERE node_id = ?", (node_id,))
            for finding in findings:
                _insert_finding(conn, finding)

    def answer_finding(
        self, node_id: str, number: int, state: FindingState, answer: str | None
    ) -> bool:
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "UPDATE node_findings SET state = ?, answer = ? WHERE node_id = ? AND number = ?",
                (state.value, answer, node_id, number),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def rule_finding(self, finding: Finding) -> bool:
        """Stores the ruling `finding` carries, with the state and severity it leaves."""
        with self.db.get_state_connection() as conn:
            cursor = conn.execute(
                "UPDATE node_findings SET state = ?, severity = ?, ruling = ?, ruled_by = ? "
                "WHERE node_id = ? AND number = ?",
                (
                    finding.state.value,
                    finding.severity.value,
                    None if finding.ruling is None else finding.ruling.value,
                    finding.ruled_by,
                    finding.node_id,
                    finding.number,
                ),
            )
            self.db.spec_commit(conn)
            return cursor.rowcount > 0

    def get_notes(self, node_id: str) -> list[Note]:
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {NOTE_COLUMNS} FROM node_notes WHERE node_id = ? ORDER BY number",
                (node_id,),
            ).fetchall()
        return [row_to_note(r) for r in rows]

    def add_note(self, note: Note) -> Note:
        with self.db.spec_transaction() as conn:
            numbered = note.model_copy(
                update={"number": _next_number(conn, "node_notes", note.node_id)}
            )
            _insert_note(conn, numbered)
        return numbered

    def replace_notes(self, node_id: str, notes: list[Note]) -> None:
        """`node_id`'s notes become these, each keeping its number."""
        with self.db.spec_transaction() as conn:
            conn.execute("DELETE FROM node_notes WHERE node_id = ?", (node_id,))
            for note in notes:
                _insert_note(conn, note)

    def add_verification_results(self, records: Collection[VerificationRecord]) -> None:
        with self.db.spec_transaction() as conn:
            for record in records:
                _insert_result(conn, record)

    def get_verification_results(self, node_id: str) -> list[VerificationRecord]:
        """Every result of `node_id`, oldest first."""
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {RESULT_COLUMNS} FROM verification_results WHERE node_id = ? ORDER BY id",
                (node_id,),
            ).fetchall()
        return [_row_to_result(r) for r in rows]

    def replace_verification_results(
        self, node_id: str, records: Collection[VerificationRecord]
    ) -> None:
        """`node_id`'s results become `records`, in their order."""
        with self.db.spec_transaction() as conn:
            conn.execute("DELETE FROM verification_results WHERE node_id = ?", (node_id,))
            for record in records:
                _insert_result(conn, record)

    def last_verification_results(
        self, node_ids: Collection[str] | None = None
    ) -> dict[tuple[str, str], VerificationRecord]:
        """Each row's latest run by `(node_id, row_key)`, for `node_ids` or every node, in one
        statement. The red a migration records proves a row without running it, so it is none."""
        where, args = "WHERE ran_by != ?", (MIGRATED_PROOF, *(node_ids or ()))
        if node_ids is not None:
            if not node_ids:
                return {}
            where += f" AND node_id IN ({','.join('?' for _ in node_ids)})"
        with self.db.get_state_connection() as conn:
            rows = conn.execute(
                f"SELECT {RESULT_COLUMNS} FROM verification_results WHERE id IN ("
                f"SELECT MAX(id) FROM verification_results {where} GROUP BY node_id, row_key)",
                args,
            ).fetchall()
        return {(r[0], r[1]): _row_to_result(r) for r in rows}

    def update_ordinal(self, node_id: str, ordinal: int) -> None:
        with self.db.get_state_connection() as conn:
            conn.execute(
                "UPDATE nodes SET ordinal = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (ordinal, node_id),
            )
            self.db.spec_commit(conn)


RESULT_COLUMNS = (
    "node_id, row_key, commit_sha, on_own_branch, passed, timed_out, ran_at, ran_by, "
    "started_at, seconds"
)


def _insert_result(conn: Any, r: VerificationRecord) -> None:
    conn.execute(
        f"INSERT INTO verification_results ({RESULT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            r.node_id,
            r.row_key,
            r.commit_sha,
            int(r.on_own_branch),
            int(r.passed),
            int(r.timed_out),
            to_db_timestamp(r.ran_at),
            r.ran_by,
            None if r.started_at is None else to_db_timestamp(r.started_at),
            r.seconds,
        ),
    )


def _row_to_result(row: tuple[Any, ...]) -> VerificationRecord:
    return VerificationRecord(
        node_id=row[0],
        row_key=row[1],
        commit_sha=row[2],
        on_own_branch=bool(row[3]),
        passed=bool(row[4]),
        timed_out=bool(row[5]),
        ran_at=parse_db_datetime(row[6]),
        ran_by=row[7],
        started_at=None if row[8] is None else parse_db_datetime(row[8]),
        seconds=row[9],
    )


FINDING_COLUMNS = (
    "node_id, number, source, severity, at, breaks, state, answer, tip, ruling, ruled_by"
)


def _insert_finding(conn: Any, f: Finding) -> None:
    conn.execute(
        f"INSERT INTO node_findings ({FINDING_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            f.node_id,
            f.number,
            f.source.value,
            f.severity.value,
            f.at,
            f.breaks,
            f.state.value,
            f.answer,
            None if f.tip is None else json.dumps(f.tip, sort_keys=True),
            None if f.ruling is None else f.ruling.value,
            f.ruled_by,
        ),
    )


def row_to_finding(row: Any) -> Finding:
    return Finding(
        node_id=row[0],
        number=row[1],
        source=FindingSource(row[2]),
        severity=Severity(row[3]),
        at=row[4],
        breaks=row[5],
        state=FindingState(row[6]),
        answer=row[7],
        tip=None if row[8] is None else json.loads(row[8]),
        ruling=None if row[9] is None else Ruling(row[9]),
        ruled_by=row[10],
    )


NOTE_COLUMNS = "node_id, number, text"


def _next_number(conn: Any, table: str, node_id: str) -> int:
    (number,) = conn.execute(
        f"SELECT COALESCE(MAX(number), 0) + 1 FROM {table} WHERE node_id = ?", (node_id,)
    ).fetchone()
    return int(number)


def _insert_note(conn: Any, n: Note) -> None:
    conn.execute(
        f"INSERT INTO node_notes ({NOTE_COLUMNS}) VALUES (?, ?, ?)", (n.node_id, n.number, n.text)
    )


def row_to_note(row: Any) -> Note:
    return Note(node_id=row[0], number=row[1], text=row[2])
