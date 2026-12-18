import itertools
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from taskmanager.core.enums import LedgerCommand, NodeKind, RelationType
from taskmanager.core.lockscope import LockKey, LockKeyError, declared_keys, unlocated_keys
from taskmanager.core.models import (
    Condition,
    Finding,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
    Note,
)
from taskmanager.core.status import DecisionStatus, Merge, Status
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.decisions.model import read_decision
from taskmanager.engine.operations import (
    OperationError,
    Operations,
    check_slug,
    is_owed_key,
    owed_refusal,
    validated_write,
)
from taskmanager.engine.snapshot import roll_up_ancestors, stored_status
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.engine.validation import (
    retired_key_refusal,
    retired_section_refusal,
    reviewed_ancestor,
)
from taskmanager.engine.verification import VerificationEngine
from taskmanager.renderers.importers.edges import EdgeRules
from taskmanager.renderers.importers.findings import FindingParsing
from taskmanager.renderers.importers.jobs import LANDINGS_KEY
from taskmanager.renderers.importers.nodes import REFUSED, NodeParsing
from taskmanager.renderers.importers.verifications import VerificationParsing


@dataclass(frozen=True)
class Imported:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    # The tree the document leaves, set only by a dry run, which commits nothing.
    tree: Snapshot | None = None


@dataclass
class _Staged:
    """One document parsed into the rows it stores, with what the store needs to place them."""

    nodes: list[Node]
    sections: list[NodeSection]
    relations: list[NodeRelation]
    verifications: dict[str, list[NodeVerification]]
    conditions: dict[str, list[Condition]]
    findings: dict[str, list[Finding]]
    notes: dict[str, list[Note]]
    moves: list[tuple[Node, Node]]
    imported: Imported
    arrived: set[str]


class BulkImporter(NodeParsing, VerificationParsing, EdgeRules, FindingParsing):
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
            "notes",
            "merge_order",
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
            "fix_disputed",
            "resync",
        }
    )
    STEP_WRITTEN_KEYS = frozenset(
        {
            "kind",
            "status",
            "outcome",
            "verdict",
            "review_cycles",
            "merge_attempts",
            "step_failures",
            "investigations",
            "resume_at",
            "fix_for",
            "claimed_from",
            "fix_disputed",
            "resync",
        }
    )
    UNSTARTED = frozenset({Status.READY, DecisionStatus.OPEN})
    # The rows that state a node's plan: a command after the latest one amends it.
    BASELINE_COMMANDS = frozenset(
        {
            LedgerCommand.IMPORT,
            LedgerCommand.SPEC_ADD,
            LedgerCommand.PLAN_ADD,
            LedgerCommand.TASK_ADD,
            LedgerCommand.DECISION_ADD,
        }
    )
    # Rows that read or probe a node and leave its definition as it was.
    INERT = frozenset(
        {
            LedgerCommand.VERIFICATION_RUN,
            LedgerCommand.TASK_HEARTBEAT,
            LedgerCommand.ATTACHMENT_CHECK,
            LedgerCommand.GATE_FLAKY,
        }
    )
    DOCUMENT_KEYS = frozenset({"spec", "plans", "tasks", "decisions"})
    VERIFICATION_KEYS = frozenset(
        {
            "type",
            "verification_type",
            "target_path",
            "expected_pattern",
            "codegraph_query_json",
            "tree",
            "count_pattern",
            "min_tests",
        }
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
        if landed := [where for where, node in self._declared_nodes(data) if LANDINGS_KEY in node]:
            raise ValueError(
                f"{REFUSED}{', '.join(landed)}: `{LANDINGS_KEY}` is written by `tm restore`, "
                "which reads an export's landings; `tm import` does not take them"
            )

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

    def _refuse_retired(self, data: dict[str, Any]) -> None:
        """A section or key tm no longer keeps is refused where it is written, naming what
        replaces it."""
        problems: list[str] = []
        for where, node in self._declared_nodes(data):
            sections = node.get("sections") or []
            keys = (
                [str(s.get("section_key") or s.get("key") or "") for s in sections]
                if isinstance(sections, list)
                else [str(k) for k in sections]
            )
            for key in keys:
                if (why := retired_section_refusal(key)) is not None:
                    problems.append(f"{where}: {why}")
            for key in node.get("frontmatter") or {}:
                if (why := retired_key_refusal(key)) is not None:
                    problems.append(f"{where}: {why}")
        if problems:
            raise ValueError(f"{REFUSED}{'; '.join(problems)}")

    def _refuse_unapproved_design(self, spec: Node) -> None:
        """A plan under a spec whose `design_gate` decision is not answered `approve` is the work
        the design's approval gates."""
        gate = spec.frontmatter.get("design_gate")
        if gate is None:
            return
        decision = self.node_repo.get_node(str(gate))
        if decision is None or decision.kind != NodeKind.DECISION:
            state = "does not exist"
        else:
            answer = read_decision(decision).answer
            if decision.status == DecisionStatus.ANSWERED and answer and answer.option == "approve":
                return
            state = f"is {decision.status.value.lower()}"
            if decision.status == DecisionStatus.ANSWERED and answer:
                state += f" {answer.option or 'with a custom answer'}"
        raise ValueError(
            f"{REFUSED}{spec.id} names {gate} as its design gate, and it {state}: "
            "the plan waits until that decision is answered approve"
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

    def _refuse_step_written_keys(self, data: dict[str, Any]) -> None:
        """A document states plan intent; the kind comes from where a node sits and the rest is
        written by the steps that run it."""
        problems = [
            f"{where}: {', '.join(stated)}"
            for where, node in self._declared_nodes(data)
            if (stated := sorted(self.STEP_WRITTEN_KEYS & set(node)))
        ]
        if problems:
            raise ValueError(
                f"{REFUSED}keys a step writes ({'; '.join(problems)}). A document states plan "
                "intent only; a node's state moves by its commands"
            )

    def _refuse_overwriting_work(self, data: dict[str, Any]) -> None:
        """A node past its start, or amended by a command since it was imported, is not rewritten
        by a document that states more than its id and its children (those only name a parent)."""
        ledger = self.ops.ledger_repo
        problems: list[str] = []
        for where, raw in self._declared_nodes(data):
            existing = self.node_repo.get_node(str(raw.get("id")))
            if existing is None or set(raw) <= {"id", "tasks"}:
                continue
            if existing.status not in self.UNSTARTED:
                problems.append(f"{where} is {existing.status.value}")
                continue
            events = ledger.events_about([existing.id])[existing.id]
            since = max(
                (i for i, e in enumerate(events) if e.command in self.BASELINE_COMMANDS),
                default=-1,
            )
            if amended := sorted(
                {str(e.command) for e in events[since + 1 :] if e.command not in self.INERT}
            ):
                problems.append(f"{where} was changed by {', '.join(amended)}")
        if problems:
            raise ValueError(
                f"{REFUSED}it would write over started or amended work ({'; '.join(problems)}); "
                "change those nodes with their own commands"
            )

    def _unlocated_keys(
        self, node: Node, parent: Node | None, spec: Node | None, keys: list[LockKey]
    ) -> list[str]:
        """The refusals of `unlocated_keys` read where the task's claim cuts its branch: the
        nearest branch of a container it lands on that exists, else the head of the branch its
        chain lands on at the top. None for a task whose repository is not cloned here or whose
        refs cannot be read."""
        repo = node.target_repo or (parent.target_repo if parent else None)
        if repo is None or all(k.key.kind == "file" for k in keys):
            return []
        repo_dir = self.node_repo.db.taskmanager_dir.parent / repo
        if not (repo_dir / ".git").exists():
            return []
        merge_on = spec.frontmatter.get("merge_on") if spec else None
        top = str(merge_on or self.ops.landing_branch(node.id, repo))
        above = [n for n in (parent, spec) if n is not None]
        refs = itertools.chain(
            (f"refs/heads/{c.branch or f'tm/{c.id}'}" for c in self._landed_on(node, above)),
            (self.ops.top_ref(repo, top), self.ops.top_ref(repo, self.ops.default_branch(repo))),
        )
        ref = next((r for r in refs if gitops.rev_parse(repo_dir, r)), None)
        if ref is None:
            return []
        return unlocated_keys(node.id, keys, lambda path: gitops.show(repo_dir, ref, path))

    def _landed_on(self, node: Node, above: list[Node]) -> Iterator[Node]:
        """The containers whose branch `node` lands on, nearest first: those of the document
        (`above`, nearest first), then the stored ones above the highest of them."""
        child = node
        while child.merge == Merge.PARENT and (
            container := above.pop(0)
            if above
            else self.node_repo.get_node(self.ops.landing_parent(child.id) or "")
        ):
            yield container
            child = container

    def _stage(
        self,
        data: dict[str, Any],
        *,
        restoring: bool,
        move: bool = False,
        strict: bool = False,
    ) -> _Staged:
        self._refuse_unknown_keys(data)
        if not restoring:
            self._refuse_retired(data)
        self._refuse_duplicate_ids(data)
        if strict:
            self._refuse_step_written_keys(data)
            self._refuse_overwriting_work(data)
        nodes: list[Node] = []
        sections: list[NodeSection] = []
        relations: list[NodeRelation] = []
        verifications: dict[str, list[NodeVerification]] = {}
        conditions: dict[str, list[Condition]] = {}
        findings: dict[str, list[Finding]] = {}
        notes: dict[str, list[Note]] = {}
        imported = Imported()
        moves: list[tuple[Node, Node]] = []
        config = self.ops.rules()
        spec: Node | None = None
        # Nodes that wait on another, themselves or through a container: what that other adds
        # is not at the target's head yet, so only the claim, which reads the branch it cuts
        # from, can tell whether a key of theirs names something.
        waiting: set[str] = set()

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
            if raw.get("depends_on") or (parent is not None and parent.id in waiting):
                waiting.add(str(raw["id"]))
            existing = self.node_repo.get_node(raw["id"])
            if existing is None:
                try:
                    check_slug(str(raw["id"]))
                except OperationError as exc:
                    raise ValueError(f"{REFUSED}id {exc}") from None
                # Imported here: archive.py reaches this module through the container.
                from taskmanager.engine.archive import archived_owner

                if raw["id"] == "guide":
                    raise ValueError(
                        f"{REFUSED}'guide' names the project guide's events, not a node"
                    )
                root = self.node_repo.db.taskmanager_dir.parent
                if (owner := archived_owner(root, str(raw["id"]))) is not None:
                    raise ValueError(
                        f"{REFUSED}'{raw['id']}' is archived: run tm spec unarchive {owner} "
                        "to bring it back"
                    )
            elif parent is not None and not self._reparents(existing, parent, move):
                self._refuse_reparent(existing, parent)
            try:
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
                keys = declared_keys(
                    node.frontmatter,
                    stated if stated is not None else self.node_repo.get_verifications(node.id),
                    strict=not restoring,
                )
            except LockKeyError as exc:
                raise ValueError(f"{REFUSED}{raw['id']}: {exc}") from None
            if (
                not restoring
                and kind == NodeKind.TASK
                and raw["id"] not in waiting
                and (existing is None or existing.status in self.UNSTARTED)
                and (problems := self._unlocated_keys(node, parent, spec, keys))
            ):
                raise ValueError(f"{REFUSED}{'; '.join(problems)}")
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
                    target_id=target,
                    relation_type=RelationType.DEPENDS_ON,
                    stage=stage,
                )
                for target, stage in map(self._parse_dep, raw.get("depends_on", []))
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
            if "notes" in raw:
                notes[node.id] = [self._parse_note(node.id, n) for n in raw["notes"]]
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

        if spec is not None and not restoring and (data.get("plans") or data.get("tasks")):
            self._refuse_unapproved_design(spec)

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
        self._refuse_landing_on_work(relations, nodes)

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

        return _Staged(
            nodes=nodes,
            sections=sections,
            relations=relations,
            verifications=verifications,
            conditions=conditions,
            findings=findings,
            notes=notes,
            moves=moves,
            imported=imported,
            arrived=arrived,
        )

    def _store(self, staged: _Staged) -> None:
        for node in staged.nodes:
            self.node_repo.save_node(node)
        for section in staged.sections:
            self.node_repo.save_section(section)
        for rel in staged.relations:
            self.node_repo.add_relation(rel)
        # A document that states a node's verifications or conditions replaces the set it had.
        for node_id, vers in staged.verifications.items():
            self.node_repo.clear_verifications(node_id)
            for ver in vers:
                self.node_repo.add_verification(ver)
        for node_id, conds in staged.conditions.items():
            for old in self.node_repo.get_conditions(node_id):
                self.node_repo.remove_condition(node_id, old.idx)
            for cond in conds:
                self.node_repo.add_condition(cond)
        for node_id, found in staged.findings.items():
            self.node_repo.replace_findings(node_id, found)
        for node_id, stated in staged.notes.items():
            self.node_repo.replace_notes(node_id, stated)
        for node, parent in staged.moves:
            if node.kind == NodeKind.PLAN:
                self.ops.move_plan(node.id, parent.id)
            else:
                self.ops.move_task(node.id, parent.id)

    def import_dict(
        self,
        data: dict[str, Any],
        *,
        move: bool = False,
        dry_run: bool = False,
        strict: bool = False,
    ) -> Imported:
        staged = self._stage(data, restoring=False, move=move, strict=strict)
        kept: list[Snapshot] = []
        with validated_write(
            self.node_repo,
            self.snapshots,
            {n.id for n in staged.nodes},
            prefix=REFUSED,
            inspect=kept.append if dry_run else None,
        ):
            self._store(staged)
            for node in staged.nodes:
                roll_up_ancestors(self.ops, node.id, arrived=node.id in staged.arrived)
        return replace(staged.imported, tree=kept[0]) if kept else staged.imported

    def restore(self, documents: Sequence[dict[str, Any]]) -> None:
        """Store an export's documents in order as one write judged against the estate before
        it. No container is re-derived: the export states every status."""
        declared = {
            str(node.get("id")) for data in documents for _, node in self._declared_nodes(data)
        }
        with validated_write(
            self.node_repo, self.snapshots, declared, prefix=REFUSED, restoring=True
        ):
            for data in documents:
                self._store(self._stage(data, restoring=True))
            for node_id in sorted(declared):
                node = self.node_repo.get_node(node_id)
                if node is not None and stored_status(node) == Status.DONE:
                    self.node_repo.db.after_commit(partial(self.ops.drop_worktrees, node_id))
