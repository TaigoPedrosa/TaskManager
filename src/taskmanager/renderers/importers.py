from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, cast

from pydantic import ValidationError

from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.models import (
    Check,
    Condition,
    Finding,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
    Note,
)
from taskmanager.core.status import (
    IN_STEP,
    ConditionStage,
    DecisionStatus,
    Outcome,
    Status,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.conditions import is_executable
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.operations import (
    OperationError,
    Operations,
    check_slug,
    child_defaults,
    is_owed_key,
    owed_refusal,
    parse_merge,
    validated_write,
)
from taskmanager.engine.snapshot import roll_up_ancestors
from taskmanager.engine.validation import reviewed_ancestor
from taskmanager.engine.verification import VerificationEngine, codegraph_flags

REFUSED = "import refused, nothing written: "


def _optional[E: StrEnum](kind: type[E], value: Any) -> E | None:
    return None if value is None else kind(value)


@dataclass(frozen=True)
class Imported:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)


class BulkImporter:
    def __init__(self, node_repo: NodeRepository, ops: Operations | None = None) -> None:
        db = node_repo.db
        self.node_repo = node_repo
        self.ops = ops or Operations(
            node_repo,
            RuntimeRepository(db),
            LedgerRepository(db),
            VerificationEngine(db.taskmanager_dir.parent),
            JobRepository(db),
        )
        self.snapshots = self.ops.snapshots

    NODE_KEYS = frozenset(
        {
            "id",
            "kind",
            "title",
            "status",
            "priority",
            "ordinal",
            "target_repo",
            "acceptable_models",
            "frontmatter",
            "sections",
            "depends_on",
            "supersedes",
            "verifications",
            "tasks",
            "review",
            "fix",
            "merge",
            "requires",
            "conditions",
            "findings",
            "checks",
            "notes",
            "land_order",
            "branch",
            "outcome",
            "verdict",
            "fix_for",
            "claimed_from",
            "review_cycles",
            "merge_attempts",
            "step_failures",
            "on_target",
            "investigations",
            "resume_at",
        }
    )
    DOCUMENT_KEYS = frozenset({"spec", "plans", "tasks", "decisions"})
    VERIFICATION_KEYS = frozenset(
        {"type", "verification_type", "target_path", "expected_pattern", "codegraph_query_json"}
    )
    CONDITION_KEYS = frozenset({"needs", "command", "stage"})

    @staticmethod
    def _declared_nodes(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Every node the document declares, each labelled by where it sits."""
        nodes: list[tuple[str, dict[str, Any]]] = []
        if isinstance(data.get("spec"), dict):
            nodes.append(("spec", data["spec"]))
        for plan in data.get("plans") or []:
            nodes.append((f"plan {plan.get('id')}", plan))
            nodes.extend((f"task {t.get('id')}", t) for t in plan.get("tasks") or [])
        nodes.extend((f"task {t.get('id')}", t) for t in data.get("tasks") or [])
        nodes.extend((f"decision {d.get('id')}", d) for d in data.get("decisions") or [])
        return nodes

    def _refuse_unknown_keys(self, data: dict[str, Any]) -> None:
        """A key nothing reads would be dropped silently, and its content with it."""
        problems: list[str] = []

        def check(where: str, doc: dict[str, Any], allowed: frozenset[str]) -> None:
            extra = sorted(set(doc) - allowed)
            if extra:
                problems.append(f"{where}: {', '.join(extra)}")

        check("document", data, self.DOCUMENT_KEYS)
        for where, node in self._declared_nodes(data):
            check(where, node, self.NODE_KEYS)
            for v in node.get("verifications") or []:
                check(f"{where} verification", v, self.VERIFICATION_KEYS)
            for c in node.get("conditions") or []:
                check(f"{where} condition", c, self.CONDITION_KEYS)
        if problems:
            raise ValueError(
                "import refused, nothing written: unknown keys ("
                + "; ".join(problems)
                + "). Section text belongs under `sections:`, other data under `frontmatter:`."
            )

    def _refuse_duplicate_ids(self, data: dict[str, Any]) -> None:
        """Two nodes declaring the same id would silently overwrite one another on save; refuse
        before the engine ever sees the document, and before any write transaction opens."""
        wheres_by_id: dict[str, list[str]] = {}
        for where, node in self._declared_nodes(data):
            wheres_by_id.setdefault(str(node.get("id")), []).append(where)
        dupes = {node_id: wheres for node_id, wheres in wheres_by_id.items() if len(wheres) > 1}
        if dupes:
            detail = "; ".join(
                f"{node_id!r} at {' and '.join(wheres)}"
                for node_id, wheres in sorted(dupes.items())
            )
            raise ValueError(f"{REFUSED}duplicate id {detail}")

    def import_dict(
        self, data: dict[str, Any], *, restoring: bool = False, move: bool = False
    ) -> Imported:
        self._refuse_unknown_keys(data)
        self._refuse_duplicate_ids(data)
        nodes: list[Node] = []
        sections: list[NodeSection] = []
        relations: list[NodeRelation] = []
        verifications: dict[str, list[NodeVerification]] = {}
        conditions: dict[str, list[Condition]] = {}
        findings: dict[str, list[Finding]] = {}
        reports: dict[str, tuple[list[Check] | None, list[Note] | None]] = {}
        imported = Imported()
        moves: list[tuple[Node, Node]] = []
        config = self.ops.rules()

        def take(
            raw: dict[str, Any],
            kind: NodeKind,
            parent: Node | None,
            reviewed: Node | None = None,
        ) -> Node:
            stated = (
                [self._parse_verification(raw["id"], v) for v in raw["verifications"]]
                if "verifications" in raw
                else None
            )
            existing = self.node_repo.get_node(raw["id"])
            if existing is None:
                try:
                    check_slug(str(raw["id"]))
                except OperationError as exc:
                    raise ValueError(f"{REFUSED}id {exc}") from None
                # Imported here: archive.py reaches this module through the container.
                from taskmanager.engine.archive import archived_owner

                root = self.node_repo.db.taskmanager_dir.parent
                if (owner := archived_owner(root, str(raw["id"]))) is not None:
                    raise ValueError(
                        f"{REFUSED}'{raw['id']}' is archived: run tm spec unarchive {owner} "
                        "to bring it back"
                    )
            elif parent is not None and not self._reparents(existing, parent, move):
                self._refuse_reparent(existing, parent)
            node = self._parse_node(
                raw,
                kind,
                config,
                existing,
                reviewed,
                stated or (),
                parentless=parent is None,
                restoring=restoring,
            )
            nodes.append(node)
            (imported.created if existing is None else imported.updated).append(node.id)
            sections.extend(self._parse_sections(node.id, raw.get("sections")))
            if (
                parent is not None
                and existing is not None
                and self._reparents(existing, parent, move)
            ):
                moves.append((node, parent))
            elif parent is not None:
                relations.append(
                    NodeRelation(
                        source_id=parent.id,
                        target_id=node.id,
                        relation_type=RelationType.CONTAINS,
                    )
                )
            relations.extend(
                NodeRelation(
                    source_id=node.id,
                    target_id=self._parse_dep(dep),
                    relation_type=RelationType.DEPENDS_ON,
                )
                for dep in raw.get("depends_on", [])
            )
            relations.extend(
                NodeRelation(
                    source_id=node.id,
                    target_id=str(old),
                    relation_type=RelationType.SUPERSEDES,
                )
                for old in raw.get("supersedes", [])
            )
            if stated is not None:
                verifications[node.id] = stated
            if "conditions" in raw:
                conditions[node.id] = [self._parse_condition(node.id, c) for c in raw["conditions"]]
            if "findings" in raw:
                findings[node.id] = [self._parse_finding(node.id, f) for f in raw["findings"]]
            if "checks" in raw or "notes" in raw:
                reports[node.id] = (
                    [self._parse_numbered(Check, node.id, c) for c in raw["checks"]]
                    if "checks" in raw
                    else None,
                    [self._parse_numbered(Note, node.id, n) for n in raw["notes"]]
                    if "notes" in raw
                    else None,
                )
            return node

        def reviewed_of(*chain: Node | None) -> Node | None:
            """The nearest reviewed node of the document's own ancestors (nearest first, flags as
            the document states them), then the stored ones above the highest of them, as
            `tm task add` reads them."""
            held = [n for n in chain if n is not None]
            if (found := next((n for n in held if n.review), None)) or not held:
                return found
            above = reviewed_ancestor(self.node_repo, held[-1].id)
            return self.node_repo.get_node(above) if above else None

        spec_data = data.get("spec")
        spec = take(spec_data, NodeKind.SPEC, None) if spec_data else None
        for p_idx, plan_data in enumerate(data.get("plans", []), start=1):
            plan_data.setdefault("ordinal", p_idx)
            plan = take(plan_data, NodeKind.PLAN, spec, reviewed_of(spec))
            for t_idx, task_data in enumerate(plan_data.get("tasks", []), start=1):
                task_data.setdefault("ordinal", t_idx)
                take(task_data, NodeKind.TASK, plan, reviewed_of(plan, spec))
        for task_data in data.get("tasks", []):
            take(task_data, NodeKind.TASK, spec, reviewed_of(spec))
        for dec_data in data.get("decisions", []):
            take(dec_data, NodeKind.DECISION, None)
        # An export carries a plan stored under no spec as it is, so a restore takes it back.
        unplaced = (
            sorted(
                p["id"] for p in data.get("plans", []) if not self.node_repo.get_parent_ids(p["id"])
            )
            if spec is None and not restoring
            else []
        )
        if unplaced:
            raise ValueError(
                f"{REFUSED}plans {unplaced} would belong to no spec; "
                "name the spec they go under with `spec: {id: <spec-id>}`"
            )

        known = {n.id for n in nodes}
        unknown = sorted(
            {
                i
                for r in relations
                for i in (r.source_id, r.target_id)
                if i not in known and self.node_repo.get_node(i) is None
            }
        )
        if unknown:
            raise ValueError(f"{REFUSED}unknown ids {unknown}")

        owed_ids = sorted({s.node_id for s in sections if is_owed_key(s.section_key)})
        if owed_ids:
            raise ValueError(f"{REFUSED}{'; '.join(owed_refusal(i) for i in owed_ids)}")

        # A container the document creates is stated whole, its children with it; only a child
        # placed under one already stored arrives under it.
        arrived = {
            r.target_id
            for r in relations
            if r.relation_type == RelationType.CONTAINS
            and self.node_repo.get_node(r.source_id) is not None
            and r.source_id not in self.node_repo.get_parent_ids(r.target_id)
        }

        with validated_write(
            self.node_repo, self.snapshots, known, prefix=REFUSED, restoring=restoring
        ):
            for node in nodes:
                self.node_repo.save_node(node)
            for section in sections:
                self.node_repo.save_section(section)
            for rel in relations:
                self.node_repo.add_relation(rel)
            # A document that states a node's checks or conditions replaces the set it had.
            for node_id, vers in verifications.items():
                self.node_repo.clear_verifications(node_id)
                for ver in vers:
                    self.node_repo.add_verification(ver)
            for node_id, conds in conditions.items():
                for old in self.node_repo.get_conditions(node_id):
                    self.node_repo.remove_condition(node_id, old.idx)
                for cond in conds:
                    self.node_repo.add_condition(cond)
            for node_id, found in findings.items():
                self.node_repo.replace_findings(node_id, found)
            for node_id, (checks, notes) in reports.items():
                self.node_repo.replace_report(node_id, checks, notes)
            for node, parent in moves:
                if node.kind == NodeKind.PLAN:
                    self.ops.move_plan(node.id, parent.id)
                else:
                    self.ops.move_task(node.id, parent.id)
            for node in nodes:
                roll_up_ancestors(self.ops, node.id, arrived=node.id in arrived)
        return imported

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
    def _parse_dep(dep: Any) -> str:
        # ValueError, not TypeError: every refusal in this module is caught as one and reported
        # as "nothing written" by the CLI and by callers that catch ValueError.
        if isinstance(dep, dict):
            raise ValueError(  # noqa: TRY004
                f"{REFUSED}a dependency is a bare id, not {dep!r}: an edge no longer carries a "
                "gate, it waits for the dependency's code to land where this node builds"
            )
        return str(dep)

    @staticmethod
    def _parse_verification(node_id: str, raw: dict[str, Any]) -> NodeVerification:
        v_type = cast("str", raw.get("verification_type") or raw.get("type"))
        ver = NodeVerification(
            node_id=node_id,
            verification_type=VerificationType(v_type),
            target_path=raw["target_path"],
            expected_pattern=raw.get("expected_pattern"),
            codegraph_query_json=raw.get("codegraph_query_json"),
        )
        try:
            codegraph_flags(ver.codegraph_query_json)
        except ValueError as e:
            raise ValueError(
                f"{REFUSED}{node_id}: codegraph_query {ver.target_path!r} {e}"
            ) from None
        return ver

    @staticmethod
    def _parse_condition(node_id: str, raw: dict[str, Any]) -> Condition:
        needs = str(raw.get("needs") or "")
        command = str(raw.get("command") or "")
        if not command.strip() or not is_executable(command):
            raise ValueError(
                f"{REFUSED}condition {needs!r} on {node_id!r} has no command that exits 0 once "
                "it holds; a wait nobody can check is a decision"
            )
        return Condition(
            node_id=node_id,
            idx=0,
            needs=needs,
            command=command,
            stage=ConditionStage(raw.get("stage", ConditionStage.CLAIM.value)),
        )

    @staticmethod
    def _parse_finding(node_id: str, raw: dict[str, Any]) -> Finding:
        # The fix and its commits answer a finding by its number, so a restore never renumbers.
        if not isinstance(raw.get("number"), int) or raw["number"] < 1:
            raise ValueError(f"{REFUSED}finding on {node_id!r} needs its number, 1 or more")
        try:
            return Finding.model_validate({**raw, "node_id": node_id})
        except ValidationError as exc:
            raise ValueError(f"{REFUSED}finding on {node_id!r}: {exc}") from None

    @staticmethod
    def _parse_numbered[M: (Check, Note)](model: type[M], node_id: str, raw: dict[str, Any]) -> M:
        # `tm task complete` reads a deletion's latest check by its number, so a restore never
        # renumbers.
        name = model.__name__.lower()
        if not isinstance(raw.get("number"), int) or raw["number"] < 1:
            raise ValueError(f"{REFUSED}{name} on {node_id!r} needs its number, 1 or more")
        try:
            return model.model_validate({**raw, "node_id": node_id})
        except ValidationError as exc:
            raise ValueError(f"{REFUSED}{name} on {node_id!r}: {exc}") from None

    @staticmethod
    def _parse_status(node_id: str, kind: NodeKind, value: Any) -> Status | DecisionStatus:
        allowed: type[Status | DecisionStatus] = (
            DecisionStatus if kind == NodeKind.DECISION else Status
        )
        try:
            status = allowed(value)
        except ValueError:
            names = ", ".join(s.value for s in allowed)
            raise ValueError(
                f"{REFUSED}node {node_id!r} has status {value!r}, which a {kind.value} cannot "
                f"hold; one of: {names}"
            ) from None
        if status in IN_STEP:
            raise ValueError(
                f"{REFUSED}node {node_id!r} has status {value!r}: a step is entered only by a "
                "claim; import it at the status its step was claimed from"
            )
        return status

    @staticmethod
    def _parse_node(
        data: dict[str, Any],
        default_kind: NodeKind,
        config: ProjectConfig,
        existing: Node | None = None,
        parent: Node | None = None,
        verifications: Sequence[NodeVerification] = (),
        *,
        parentless: bool = False,
        restoring: bool = False,
    ) -> Node:
        """A key the document omits keeps the value the node already has, so importing a document
        again never resets the progress recorded since; a key it states wins. Frontmatter merges
        key by key, a null removing the key; a restore stores it exactly as stated. A new node's flags
        the document leaves out come from `child_defaults`, read against `parent` and the
        `verifications` the document declares."""

        def pick(key: str, default: Any) -> Any:
            if key in data:
                return data[key]
            return getattr(existing, key) if existing is not None else default

        def frontmatter() -> Any:
            if restoring or existing is None or "frontmatter" not in data:
                return pick("frontmatter", {})
            merged = {**existing.frontmatter, **(data["frontmatter"] or {})}
            return {k: v for k, v in merged.items() if v is not None}

        def flag(key: str) -> bool | None:
            value = pick(key, None)
            return None if value is None else bool(value)

        node_id = data["id"]
        kind = NodeKind(data.get("kind", default_kind))
        title = pick("title", None)
        if title is None:
            raise ValueError(
                f"{REFUSED}node {node_id!r} has no title and none exists to fall back to"
            )
        status: Status | DecisionStatus
        if "status" in data:
            status = BulkImporter._parse_status(node_id, kind, data["status"])
        elif existing is not None:
            status = existing.status
        else:
            status = DecisionStatus.OPEN if kind == NodeKind.DECISION else Status.READY
        try:
            node = Node(
                id=node_id,
                kind=kind,
                title=title,
                status=status,
                priority=pick("priority", 50),
                ordinal=pick("ordinal", 0),
                target_repo=pick("target_repo", None),
                acceptable_models=pick("acceptable_models", []),
                frontmatter=frontmatter(),
                requires=list(pick("requires", [])),
                land_order=list(pick("land_order", [])),
                branch=pick("branch", None),
                outcome=_optional(Outcome, pick("outcome", None)),
                verdict=pick("verdict", None),
                fix_for=_optional(Outcome, pick("fix_for", None)),
                # A stated status is never a step, so it ends any step the node was in.
                claimed_from=_optional(
                    Status,
                    data.get("claimed_from") if "status" in data else pick("claimed_from", None),
                ),
                review_cycles=int(pick("review_cycles", 0)),
                merge_attempts=int(pick("merge_attempts", 0)),
                step_failures=int(pick("step_failures", 0)),
                # A stated status says where the node is, as a reset does: on its target only
                # at LANDED or COMPLETED, unless the document states `on_target` beside it.
                on_target=data.get("on_target", False)
                if "status" in data
                else pick("on_target", False),
                investigations=int(pick("investigations", 0)),
                resume_at=_optional(
                    Status,
                    data.get("resume_at") if "status" in data else pick("resume_at", None),
                ),
            )
        except ValidationError as exc:
            reasons = "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
            raise ValueError(f"{REFUSED}{reasons}") from None
        try:
            merge = None if (value := pick("merge", None)) is None else parse_merge(value)
        except OperationError as exc:
            raise ValueError(f"{REFUSED}node {node_id!r}: {exc}") from None
        node = child_defaults(
            node,
            parent,
            verifications,
            config=config,
            review=flag("review"),
            fix=flag("fix"),
            merge=merge,
            parentless=parentless,
        )
        if node.fix and not node.review:
            raise ValueError(
                f"{REFUSED}node {node_id!r} sets fix without review: a rejection is fixed by "
                "the node that was reviewed; set review or drop fix"
            )
        return node

    @staticmethod
    def _parse_sections(node_id: str, sections_data: Any) -> list[NodeSection]:
        parsed: list[NodeSection] = []
        if not sections_data:
            return parsed

        if isinstance(sections_data, list):
            for idx, item in enumerate(sections_data, start=1):
                if isinstance(item, NodeSection):
                    parsed.append(item)
                elif isinstance(item, dict):
                    sec_key = str(item.get("section_key") or item.get("key") or f"section_{idx}")
                    header = str(item.get("header") or f"## {sec_key.capitalize()}")
                    content = str(item.get("content", ""))
                    ordinal = int(item.get("ordinal", idx))
                    parsed.append(
                        NodeSection(
                            node_id=node_id,
                            section_key=sec_key,
                            ordinal=ordinal,
                            header=header,
                            content=content,
                        )
                    )
        elif isinstance(sections_data, dict):
            for idx, (key, val) in enumerate(sections_data.items(), start=1):
                if isinstance(val, dict):
                    sec_key = str(val.get("section_key") or val.get("key") or key)
                    header = str(val.get("header") or f"## {sec_key.capitalize()}")
                    content = str(val.get("content", ""))
                    ordinal = int(val.get("ordinal", idx))
                else:
                    sec_key = str(key)
                    header = f"## {sec_key.capitalize()}"
                    content = str(val)
                    ordinal = idx
                parsed.append(
                    NodeSection(
                        node_id=node_id,
                        section_key=sec_key,
                        ordinal=ordinal,
                        header=header,
                        content=content,
                    )
                )

        return parsed
