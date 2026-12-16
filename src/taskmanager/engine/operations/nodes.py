from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from taskmanager.core.enums import (
    CONTAINERS,
    LedgerCommand,
    NodeKind,
    RelationType,
    TransferMode,
)
from taskmanager.core.lockscope import (
    LockKey,
    LockKeyError,
    declared_keys,
    lock_domain,
    parse_key,
)
from taskmanager.core.models import (
    Node,
    NodeRelation,
    NodeVerification,
)
from taskmanager.core.status import (
    Action,
    Merge,
    Status,
)
from taskmanager.db.runtime_repo import describe_conflicts, lock_row
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
    _merge_on,
    check_slug,
    child_defaults,
    parse_merge,
)
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    key_holders,
    roll_up_ancestors,
    sensitive_areas,
)
from taskmanager.engine.validation import retired_key_refusal

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations

# A task whose branch holds work that has not reached its landing target.
_KEY_LISTS = frozenset({"declared_files", "shared_files"})


def checked_keys(frontmatter: dict[str, Any], verifications: Sequence[NodeVerification]) -> None:
    """Refuses, before anything is stored, frontmatter whose lock keys `declared_keys` does not
    read."""
    try:
        declared_keys(frontmatter, verifications)
    except LockKeyError as exc:
        raise OperationError(str(exc), 400) from None


class NodeWrites(OperationsCore):
    def add_spec(
        self,
        title: str,
        slug: str | None = None,
        priority: int = 50,
        order: int = 0,
        review: bool = True,
        fix: bool = True,
        merge_on: str | None = None,
    ) -> str:
        self._validate_priority(priority)
        if slug:
            check_slug(slug)
        touched: set[str] = set()
        with self._checked(touched):
            spec_id = self._new_id(slug or None, "S")
            touched.add(spec_id)
            node = Node(
                id=spec_id,
                kind=NodeKind.SPEC,
                title=title,
                priority=priority,
                ordinal=order,
                status=Status.READY,
                review=review,
                fix=fix,
                merge=Merge.SPEC,
                frontmatter=_merge_on(merge_on),
            )
            self._refuse_fix_without_review(node)
            self.node_repo.save_node(node)
        self._ledger(
            LedgerCommand.SPEC_ADD,
            target_id=spec_id,
            payload={
                "title": title,
                "priority": priority,
                "ordinal": order,
                "review": review,
                "fix": fix,
                **_merge_on(merge_on),
            },
        )
        return spec_id

    def add_plan(
        self,
        title: str,
        spec: str,
        slug: str | None = None,
        priority: int = 50,
        order: int = 0,
        review: bool | None = None,
        fix: bool | None = None,
        merge: str | None = None,
        merge_on: str | None = None,
    ) -> str:
        self._validate_priority(priority)
        parent = self.node_repo.get_node(spec)
        if parent is None:
            raise OperationError(f"spec '{spec}' not found", 404)
        if parent.kind != NodeKind.SPEC:
            raise OperationError(f"'{spec}' is not a spec; a plan goes under a spec", 400)
        if slug:
            check_slug(slug)
        parsed_merge = None if merge is None else parse_merge(merge)
        touched: set[str] = set()
        with self._checked(touched):
            plan_id = self._new_id(f"{spec}-{slug}" if slug else None, f"{spec}-P")
            touched.add(plan_id)
            plan_node = child_defaults(
                Node(
                    id=plan_id,
                    kind=NodeKind.PLAN,
                    title=title,
                    priority=priority,
                    ordinal=order,
                    status=Status.READY,
                    frontmatter=_merge_on(merge_on),
                ),
                self._reviewed_parent(parent),
                config=self.rules(),
                review=review,
                fix=fix,
                merge=parsed_merge,
            )
            self._refuse_fix_without_review(plan_node)
            self.node_repo.save_node(plan_node)
            self.node_repo.add_relation(
                NodeRelation(source_id=spec, target_id=plan_id, relation_type=RelationType.CONTAINS)
            )
            roll_up_ancestors(cast("Operations", self), plan_id)
        self._ledger(
            LedgerCommand.PLAN_ADD,
            target_id=plan_id,
            payload={
                "title": title,
                "spec": spec,
                "ordinal": order,
                "review": plan_node.review,
                "fix": plan_node.fix,
                "merge": plan_node.merge.value,
            },
        )
        return plan_id

    def add_task(
        self,
        title: str,
        plan: str,
        slug: str | None = None,
        priority: int = 50,
        order: int = 0,
        depends_on: list[str] | None = None,
        models: list[str] | None = None,
        review: bool | None = None,
        fix: bool | None = None,
        merge: str | None = None,
        requires: list[str] | None = None,
        frontmatter: dict[str, Any] | None = None,
        repo: str | None = None,
    ) -> str:
        self._validate_priority(priority)
        parent = self.node_repo.get_node(plan)
        if parent is None:
            raise OperationError(f"plan '{plan}' not found", 404)
        if parent.kind != NodeKind.PLAN:
            raise OperationError(f"'{plan}' is not a plan; a task goes under a plan", 400)
        missing_deps = [d for d in (depends_on or []) if self.node_repo.get_node(d) is None]
        if missing_deps:
            raise OperationError(f"dependency not found: {', '.join(missing_deps)}", 404)
        if slug:
            check_slug(slug)
        parsed_merge = None if merge is None else parse_merge(merge)
        checked_keys(frontmatter or {}, ())
        for key in frontmatter or {}:
            if (retired := retired_key_refusal(key)) is not None:
                raise OperationError(retired, 400)
        touched: set[str] = set()
        with self._checked(touched):
            task_id = self._new_id(f"{plan}-{slug}" if slug else None, f"{plan}-T")
            touched.add(task_id)
            task_node = child_defaults(
                Node(
                    id=task_id,
                    kind=NodeKind.TASK,
                    title=title,
                    priority=priority,
                    ordinal=order,
                    acceptable_models=models or [],
                    frontmatter=frontmatter or {},
                    status=Status.READY,
                    requires=requires or [],
                    target_repo=repo,
                ),
                self._reviewed_parent(parent),
                config=self.rules(),
                review=review,
                fix=fix,
                merge=parsed_merge,
            )
            self._refuse_fix_without_review(task_node)
            self.node_repo.save_node(task_node)
            self.node_repo.add_relation(
                NodeRelation(source_id=plan, target_id=task_id, relation_type=RelationType.CONTAINS)
            )
            for dep in depends_on or []:
                self.node_repo.add_relation(
                    NodeRelation(
                        source_id=task_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                    )
                )
            roll_up_ancestors(cast("Operations", self), task_id)

        self._ledger(
            LedgerCommand.TASK_ADD, target_id=task_id, payload={"title": title, "plan": plan}
        )
        return task_id

    def update_node(
        self,
        node_id: str,
        title: str | None = None,
        priority: int | None = None,
        models: list[str] | None = None,
        repo: str | None = None,
        frontmatter_set: dict[str, Any] | None = None,
        frontmatter_unset: list[str] | None = None,
        review: bool | None = None,
        fix: bool | None = None,
        merge: str | None = None,
        requires: list[str] | None = None,
        merge_order: list[str] | None = None,
        recut: Callable[[list[str]], Callable[[], None]] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        # The node is read under the write lock: a concurrent attach or update cannot be
        # written back over by this copy.
        with self._checked({node_id}, recut):
            node = self.node_repo.get_node(node_id)
            if node is None:
                raise OperationError(f"task '{node_id}' not found", 404)
            changed: dict[str, Any] = {}
            if title is not None:
                node.title = title
                changed["title"] = title
            if priority is not None:
                if not 1 <= priority <= 100:
                    raise OperationError("priority is 1-100", 400)
                node.priority = priority
                changed["priority"] = priority
            if models is not None:
                node.acceptable_models = models
                changed["acceptable_models"] = node.acceptable_models
            if repo is not None:
                node.target_repo = repo
                changed["target_repo"] = repo
            before = self._declared_before(node_id, frontmatter_set)
            for key, value in (frontmatter_set or {}).items():
                if (retired := retired_key_refusal(key)) is not None:
                    raise OperationError(retired, 400)
                node.frontmatter[key] = value
                changed[f"frontmatter.{key}"] = value
            for key in frontmatter_unset or []:
                node.frontmatter.pop(key, None)
                changed[f"frontmatter.{key}"] = None
            rekeyed = {*(frontmatter_set or {}), *(frontmatter_unset or [])} & {
                *_KEY_LISTS,
                "files",
            }
            if rekeyed:
                checked_keys(node.frontmatter, self.node_repo.get_verifications(node_id))
            # A node that turns sensitive gains its review and fix, unless the same call writes
            # a flag itself.
            if sensitive_areas(node) and "sensitive" in (frontmatter_set or {}):
                if review is None and not node.review:
                    review = True
                if fix is None and not node.fix:
                    fix = True
            if review is not None or fix is not None:
                self.refuse_leased_brief(node_id, token)
            if review is not None:
                node.review = review
                changed["review"] = review
            if fix is not None:
                node.fix = fix
                changed["fix"] = fix
            if merge is not None:
                node.merge = parse_merge(merge)
                changed["merge"] = node.merge.value
            if requires is not None:
                node.requires = requires
                changed["requires"] = requires
            if merge_order is not None:
                if node.kind not in CONTAINERS:
                    raise OperationError(
                        "merge_order orders a plan's or a spec's repositories; a task lands in its "
                        "one target_repo",
                        400,
                    )
                node.merge_order = merge_order
                changed["merge_order"] = merge_order
            if not changed:
                raise OperationError("nothing to update", 400)
            self._refuse_fix_without_review(node)
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node, keep_cycle=True)
            if _KEY_LISTS & set(frontmatter_set or {}):
                self._lock_declared_files(node_id, before)
        self._ledger(LedgerCommand.TASK_UPDATE, target_id=node_id, payload=changed)
        return changed

    def _declared_before(
        self, node_id: str, frontmatter_set: dict[str, Any] | None
    ) -> list[LockKey]:
        """The keys a node declares before an update that rewrites a key list, to tell the added
        ones."""
        if not _KEY_LISTS & set(frontmatter_set or {}):
            return []
        return self.node_repo.declared_keys(node_id)

    def declare_files(self, node_id: str, paths: list[str], shared: bool = False) -> list[str]:
        """Adds the keys `paths` write to the ones `node_id` declares, exclusive or `shared`, and
        locks them under its live lease. Without `shared` a key already shared becomes exclusive.
        Nothing is written when a lock row or a started task whose code has not landed in the
        step's domain holds a key that conflicts; returns every key the node now declares."""
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"task '{node_id}' not found", 404)
        try:
            wanted = list(dict.fromkeys(str(parse_key(p.strip())) for p in paths if p.strip()))
        except LockKeyError as exc:
            raise OperationError(str(exc), 400) from None
        if not wanted:
            raise OperationError("give at least one path to declare", 400)
        exclusive = list(node.frontmatter.get("declared_files") or [])
        held_shared = list(node.frontmatter.get("shared_files") or [])
        if shared:
            if clash := [k for k in wanted if k in exclusive]:
                raise OperationError(
                    f"Nothing changed: {', '.join(clash)} already declared exclusive", 409
                )
            held_shared += [k for k in wanted if k not in held_shared]
            changed = {"shared_files": held_shared}
        else:
            exclusive += [k for k in wanted if k not in exclusive]
            held_shared = [k for k in held_shared if k not in wanted]
            changed = {"declared_files": exclusive}
            if "shared_files" in node.frontmatter:
                changed["shared_files"] = held_shared
        self.update_node(node_id, frontmatter_set=changed)
        return [*exclusive, *held_shared]

    def _lock_declared_files(self, node_id: str, before: Sequence[LockKey]) -> None:
        """A claim locks the files its node declares when it starts, so a key declared on a node
        that already holds a lease is locked here, in the same write, or refused: by a live row,
        or by a started task of the step's domain whose code has not landed there."""
        lease = self.runtime_repo.get_lease(node_id)
        if lease is None or lease.action not in (Action.IMPLEMENT, Action.FIX):
            return
        snapshot = self.snapshots.build()
        domain = lock_domain(snapshot, node_id, lease.action)
        added = [k for k in self.node_repo.declared_keys(node_id) if k not in before]
        meets = key_holders(snapshot, node_id, domain, added)
        if meets:
            raise OperationError(
                "Nothing changed: "
                + "; ".join(
                    f"{key.key} ({key.mode}) conflicts with {holder}'s {theirs.key} "
                    f"({theirs.mode}) in {domain}"
                    for key, holder, theirs in meets
                ),
                409,
            )
        locks = [
            lock_row(domain, key, node_id) for key in SnapshotBuilder.lock_set(node_id, snapshot)
        ]
        held = self.runtime_repo.lock_more(node_id, locks)
        if held:
            raise OperationError(f"Nothing changed: {describe_conflicts(locks, held)}", 409)

    def set_dependencies(self, node_id: str, add: list[str], remove: list[str]) -> list[str]:
        if self.node_repo.get_node(node_id) is None:
            raise OperationError(f"Task '{node_id}' not found", 404)
        current = set(self.node_repo.get_dependencies(node_id))
        problems = [
            f"'{dep}' does not exist" for dep in add if self.node_repo.get_node(dep) is None
        ]
        problems += [f"'{dep}' is not a dependency" for dep in remove if dep not in current]
        if problems:
            raise OperationError(f"Nothing changed: {'; '.join(problems)}", 409)
        with self._checked({node_id}):
            for dep in add:
                self.node_repo.add_relation(
                    NodeRelation(
                        source_id=node_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                    )
                )
            for dep in remove:
                self.node_repo.remove_relation(node_id, dep, RelationType.DEPENDS_ON)
        self._ledger(
            LedgerCommand.TASK_DEPENDS,
            target_id=node_id,
            payload={"add": add, "remove": remove},
        )
        return self.node_repo.get_dependencies(node_id)

    def supersede(
        self, old_id: str, new_id: str, transfer_blocks: str = TransferMode.ALL.value
    ) -> None:
        touched = {old_id, new_id}
        # The old node is read under the write lock, so a concurrent edit is not saved back over.
        with self._checked(touched):
            old_node = self.node_repo.get_node(old_id)
            if not old_node:
                raise OperationError(f"Task '{old_id}' not found", 404)
            if old_node.kind == NodeKind.DECISION:
                raise OperationError(
                    f"'{old_id}' is a decision; use `tm decision` to close it", 400
                )
            if new_id == old_id or self.node_repo.get_node(new_id) is None:
                raise OperationError(
                    f"Replacement task '{new_id}' not found; nothing was changed", 400
                )
            blocked = self.node_repo.get_blocked_by(old_id)
            touched.update(blocked)
            tb_val = transfer_blocks.strip().lower()
            custom_ids = [x.strip() for x in transfer_blocks.split(",") if x.strip()]
            if tb_val not in (TransferMode.ALL.value, TransferMode.NONE.value):
                strangers = [i for i in custom_ids if i not in blocked]
                if strangers or not custom_ids:
                    raise OperationError(
                        f"transfer_blocks is '{TransferMode.ALL}', '{TransferMode.NONE}' or a "
                        f"comma-separated list of nodes waiting on '{old_id}'; got "
                        f"'{transfer_blocks}'",
                        400,
                    )
            old_node.status = Status.SUPERSEDED
            old_node.claimed_from = None
            old_node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(old_node)
            self.node_repo.add_relation(
                NodeRelation(
                    source_id=new_id, target_id=old_id, relation_type=RelationType.SUPERSEDES
                )
            )
            if tb_val in (TransferMode.ALL.value, TransferMode.NONE.value):
                self.node_repo.transfer_blocks(old_id, new_id, TransferMode(tb_val))
            else:
                self.node_repo.transfer_blocks(
                    old_id, new_id, TransferMode.CUSTOM, custom_ids=custom_ids
                )
            roll_up_ancestors(cast("Operations", self), old_id)

        self._ledger(
            LedgerCommand.TASK_SUPERSEDE,
            target_id=old_id,
            payload={"superseded_by": new_id, "transfer_blocks": transfer_blocks},
        )

    def move_task(self, task_id: str, plan_id: str) -> None:
        self._move(task_id, plan_id, NodeKind.TASK, NodeKind.PLAN, LedgerCommand.TASK_MOVE)

    def move_plan(self, plan_id: str, spec_id: str) -> None:
        """A plan, its tasks with it, under another spec that lands on the same branch."""
        self._move(plan_id, spec_id, NodeKind.PLAN, NodeKind.SPEC, LedgerCommand.PLAN_MOVE)

    def _move(
        self, node_id: str, parent_id: str, kind: NodeKind, parent_kind: NodeKind, command: str
    ) -> None:
        with self._checked({node_id}):
            node = self.node_repo.get_node(node_id)
            if node is None:
                raise OperationError(f"{kind.value.capitalize()} '{node_id}' not found", 404)
            if node.kind != kind:
                raise OperationError(f"'{node_id}' is not a {kind.value}", 400)
            parent = self.node_repo.get_node(parent_id)
            if parent is None:
                raise OperationError(
                    f"{parent_kind.value.capitalize()} '{parent_id}' not found", 404
                )
            if parent.kind != parent_kind:
                raise OperationError(f"'{parent_id}' is not a {parent_kind.value}", 400)
            if kind == NodeKind.PLAN:
                self._refuse_retarget(node_id, parent_id)
            # The old parent is read under the write lock, or a concurrent move leaves the node
            # with two parents.
            parents = self.node_repo.get_parent_ids(node_id)
            old_parent = parents[0] if parents else None
            if old_parent is not None:
                self.node_repo.remove_relation(old_parent, node_id, RelationType.CONTAINS)
            self.node_repo.add_relation(
                NodeRelation(
                    source_id=parent_id, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )
            roll_up_ancestors(cast("Operations", self), node_id, arrived=old_parent != parent_id)
            if old_parent is not None:
                roll_up_ancestors(cast("Operations", self), old_parent, include_self=True)
        self._ledger(command, target_id=node_id, payload={"from": old_parent, "to": parent_id})

    def _refuse_retarget(self, plan_id: str, spec_id: str) -> None:
        repos: list[str | None] = [*self.repos_of(plan_id)] or [None]
        for repo in repos:
            here, there = self.landing_branch(plan_id, repo), self.landing_branch(spec_id, repo)
            if here != there:
                raise OperationError(
                    f"{plan_id} lands on {here} and {spec_id} on {there}: a plan moves only "
                    "to a spec that lands on the same branch",
                    409,
                )
