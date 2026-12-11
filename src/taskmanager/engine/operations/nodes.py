from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from taskmanager.core.enums import (
    CONTAINERS,
    LedgerCommand,
    NodeKind,
    RelationType,
    TransferMode,
)
from taskmanager.core.models import (
    Node,
    NodeRelation,
)
from taskmanager.core.status import (
    IN_STEP,
    Action,
    Merge,
    Status,
)
from taskmanager.db.runtime_repo import keys_overlap
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
    _land_on,
    check_slug,
    child_defaults,
    parse_merge,
)
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    locked_keys,
    roll_up_ancestors,
    sensitive_areas,
)
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.engine.validation import retired_key_refusal

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations

# A task whose branch holds work that has not reached its landing target.
_STARTED = IN_STEP | {Status.IMPLEMENTED, Status.REVIEWED, Status.FIXED, Status.FAILED}


class NodeWrites(OperationsCore):
    def add_spec(
        self,
        title: str,
        slug: str | None = None,
        priority: int = 50,
        order: int = 0,
        review: bool = True,
        fix: bool = True,
        land_on: str | None = None,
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
                frontmatter=_land_on(land_on),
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
                **_land_on(land_on),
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
        land_on: str | None = None,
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
                    frontmatter=_land_on(land_on),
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
        land_order: list[str] | None = None,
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
            for key, value in (frontmatter_set or {}).items():
                if (retired := retired_key_refusal(key)) is not None:
                    raise OperationError(retired, 400)
                node.frontmatter[key] = value
                changed[f"frontmatter.{key}"] = value
            for key in frontmatter_unset or []:
                node.frontmatter.pop(key, None)
                changed[f"frontmatter.{key}"] = None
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
            if land_order is not None:
                if node.kind not in CONTAINERS:
                    raise OperationError(
                        "land_order orders a plan's or a spec's repositories; a task lands in its "
                        "one target_repo",
                        400,
                    )
                node.land_order = land_order
                changed["land_order"] = land_order
            if not changed:
                raise OperationError("nothing to update", 400)
            self._refuse_fix_without_review(node)
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node, keep_cycle=True)
            if "declared_files" in (frontmatter_set or {}):
                self._lock_declared_files(node_id)
        self._ledger(LedgerCommand.TASK_UPDATE, target_id=node_id, payload=changed)
        return changed

    def declare_files(self, node_id: str, paths: list[str]) -> list[str]:
        """Appends `paths` to the files `node_id` declares and locks them under its live lease;
        nothing is written when a started task whose code has not landed declares one."""
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"task '{node_id}' not found", 404)
        wanted = list(dict.fromkeys(p.strip() for p in paths if p.strip()))
        if not wanted:
            raise OperationError("give at least one path to declare", 400)
        held = self._declared_by_started_tasks(self.snapshots.build(), node_id, wanted)
        if held:
            raise OperationError(
                "Nothing changed: "
                + "; ".join(f"{path} is declared by {who}" for path, who in held.items()),
                409,
            )
        current = list(node.frontmatter.get("declared_files") or [])
        merged = [*current, *(p for p in wanted if p not in current)]
        self.update_node(node_id, frontmatter_set={"declared_files": merged})
        return merged

    @staticmethod
    def _declared_by_started_tasks(
        snapshot: Snapshot, node_id: str, wanted: list[str]
    ) -> dict[str, str]:
        """Each of `wanted` that another task declares in the same repository while its work is
        under way or awaits landing, mapped to that task."""
        data = snapshot.graph_data()
        repo = snapshot.nodes[node_id].repo
        keys = {key: path for path in wanted for key in locked_keys(snapshot, repo, [path])}
        found: dict[str, str] = {}
        for other_id, other in snapshot.nodes.items():
            if (
                other_id == node_id
                or other.kind in CONTAINERS
                or other.repo != repo
                or snapshot.on_target(other_id)
                or other.status not in _STARTED
            ):
                continue
            theirs = SnapshotBuilder._declared_files(other_id, data)
            for key in locked_keys(snapshot, repo, theirs):
                for mine, path in keys.items():
                    if keys_overlap(mine, key):
                        found.setdefault(path, other_id)
        return found

    def _lock_declared_files(self, node_id: str) -> None:
        """A claim locks the files its node declares when it starts, so a file declared on a
        node that already holds a lease is locked here, in the same write, or refused."""
        lease = self.runtime_repo.get_lease(node_id)
        if lease is None or lease.action not in (Action.IMPLEMENT, Action.FIX):
            return
        held = self.runtime_repo.lock_more(
            node_id, SnapshotBuilder.lock_set(node_id, self.snapshots.build())
        )
        if held:
            raise OperationError(
                "Nothing changed: "
                + "; ".join(f"{path} is held by {who}" for path, who in held.items()),
                409,
            )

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
