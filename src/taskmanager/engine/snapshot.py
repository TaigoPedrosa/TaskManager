import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache, partial
from hashlib import sha256
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final, Literal

from taskmanager.core.display import Facts, display_status, phase
from taskmanager.core.enums import CONTAINERS, NodeKind, RelationType, VerificationType
from taskmanager.core.lifecycle import Cycle, LifecycleError, claim, next_action
from taskmanager.core.lockscope import (
    Holder,
    LockKey,
    Release,
    Wait,
    conflicts,
    declared_paths,
    lock_domain,
    released_holds,
    union_keys,
)
from taskmanager.core.models import Finding, LedgerEvent, Node
from taskmanager.core.rollup import rollup
from taskmanager.core.status import (
    EXITS,
    IN_STEP,
    ON_TARGET,
    SET_ASIDE,
    Action,
    ConditionStage,
    DecisionStatus,
    FindingState,
    JobKind,
    JobState,
    Merge,
    Severity,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository, _command_hash
from taskmanager.db.graph_reader import GraphData, read_graph
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import (
    NodeRepository,
    is_locked_path,
    locked_key,
    node_keys,
)
from taskmanager.db.runtime_repo import RuntimeRepository, row_key
from taskmanager.db.utils import lease_alive
from taskmanager.engine.chains import meeting, merge_chain, satisfied
from taskmanager.engine.config import ConfigStore, ProjectConfig
from taskmanager.engine.rows import row_refusal
from taskmanager.engine.stepgraph import SnapNode, Snapshot, migration_holders

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations

# A job stopped for an agent still owns its node's worktree and lease, as a running one does.
_LIVE_JOB = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})
_LOCKING = frozenset({Action.IMPLEMENT, Action.FIX})
_NOT_STARTED = frozenset({Status.READY}) | EXITS
# `tm verify run --ref` exports TM_VERIFY_REF, so an `origin/main` fallback inside this
# expansion follows the ref being verified; only a bare `origin/main` pins a check to main.
_VERIFY_REF_EXPANSION = re.compile(r"\$\{TM_VERIFY_REF:-[^}]*\}")
ORIGIN_MAIN: Final = "origin/main"
# A longer ref name (`origin/maintenance`, `origin/main-v2`) is a different branch.
_ORIGIN_MAIN_REF = re.compile(rf"(?<!\w){ORIGIN_MAIN}(?![\w/-])")


def writes_migration(files: list[str], migrations: Collection[str]) -> bool:
    """Whether any of `files` falls under one of its repository's `migrations` globs."""
    return any(_under(f, glob) for f in files for glob in migrations)


# A wave simulation asks this of every node's declared files on every step it plays, about a
# million times on an estate of a few hundred nodes; the paths and globs are few and fixed.
@cache
def _under(path: str, glob: str) -> bool:
    return PurePosixPath(path).full_match(glob)


def names_origin_main(command: str) -> bool:
    return _ORIGIN_MAIN_REF.search(_VERIFY_REF_EXPANSION.sub("", command)) is not None


def sensitive_areas(node: Node) -> tuple[str, ...]:
    """What `node`'s `sensitive:` frontmatter key names: one area, or a list of them."""
    value = node.frontmatter.get("sensitive")
    if value is None:
        return ()
    return tuple(str(area) for area in (value if isinstance(value, list) else [value]))


def locked_keys(snapshot: Snapshot, repo: str | None, keys: Iterable[LockKey]) -> list[LockKey]:
    """`keys` declared by a node targeting `repo`, each path keyed to that repository as
    `locked_key` keys it, its `unlocked_files` left out."""
    unlocked = snapshot.config.repo(repo).unlocked_files
    return [
        LockKey(replace(k.key, path=locked_key(repo, k.key.path)), k.mode)
        for k in keys
        if is_locked_path(k.key.path, unlocked)
    ]


def stored_status(node: Node) -> Status | DecisionStatus:
    return node.status


def is_sensitive(node: Node, files: list[str], config: ProjectConfig) -> bool:
    """`node` alone, `files` being its declared files: a node writing a migration is sensitive
    without the key."""
    migrations = config.repo(node.target_repo).migrations
    return bool(sensitive_areas(node)) or writes_migration(files, migrations)


def cycle_of(node: Node, sensitive: bool, findings: Sequence[Finding]) -> Cycle:
    """`node`'s cycle. `sensitive` holds when `node` or any node under it is: a container's
    landing brings every descendant's code, a superseded one's included, so its fix may touch
    any of it. `findings` are `node`'s own."""
    if not isinstance(node.status, Status):
        raise ValueError(f"decision {node.id!r} has no cycle")  # noqa: TRY004
    return Cycle(
        status=node.status,
        container=node.kind in CONTAINERS,
        review=node.review,
        fix=node.fix,
        sensitive=sensitive,
        outcome=node.outcome,
        fix_for=node.fix_for,
        claimed_from=node.claimed_from,
        review_cycles=node.review_cycles,
        review_counted=node.review_counted,
        merge_attempts=node.merge_attempts,
        step_failures=node.step_failures,
        minors=any(f.severity == Severity.MINOR and f.state == FindingState.OPEN for f in findings),
        on_target=node.on_target,
        investigations=node.investigations,
        resume_at=node.resume_at,
        fix_disputed=node.fix_disputed,
        onto_target=node.merge == Merge.SPEC,
        resync=bool(node.resync),
    )


def cycle_in(snapshot: Snapshot, node: Node) -> Cycle:
    """`node`'s cycle, its declared files and its subtree read from `snapshot`'s one bulk read."""
    files = declared_paths(node_keys(node, snapshot.graph_data().verifications.get(node.id, [])))
    under = (snapshot.nodes[d] for d in snapshot.descendants(node.id))
    return cycle_of(
        node,
        is_sensitive(node, files, snapshot.config)
        or any(n.sensitive or n.writes_migration for n in under),
        snapshot.graph_data().findings.get(node.id, []),
    )


def apply_cycle(node: Node, c: Cycle) -> Node:
    """`node` carrying `c`'s stored fields, for a writer to save."""
    return node.model_copy(
        update={
            "status": c.status,
            "claimed_from": c.claimed_from,
            "outcome": c.outcome,
            "fix_for": c.fix_for,
            "review_cycles": c.review_cycles,
            "review_counted": c.review_counted,
            "merge_attempts": c.merge_attempts,
            "step_failures": c.step_failures,
            "on_target": c.on_target,
            "investigations": c.investigations,
            "resume_at": c.resume_at,
            "fix_disputed": c.fix_disputed,
            "resync": node.resync if c.resync else {},
            "updated_at": datetime.now(tz=UTC),
        }
    )


def node_busy(
    runtime_repo: RuntimeRepository, job_repo: JobRepository | None, node_id: str
) -> bool:
    """A live lease or an unfinished job: a step is running, and nothing may move the node. A
    running command job counts as the step it runs under, until that step's end expires it."""
    lease = runtime_repo.get_lease(node_id)
    if lease is not None and lease_alive(
        lease.ttl_seconds, lease.last_heartbeat, datetime.now(tz=UTC)
    ):
        return True
    return job_repo is not None and any(j.state in _LIVE_JOB for j in job_repo.for_node(node_id))


def roll_up_ancestors(
    ops: Operations, node_id: str, *, include_self: bool = False, arrived: bool = False
) -> list[tuple[str, Status]]:
    """Re-derive each ancestor container's status after a change under it (and `node_id`'s own
    with `include_self`), in the caller's transaction, and return every container that moved
    with its new status. The only rollup: a container reaching IMPLEMENTED with nothing left to
    land is landed already, one reaching DEFERRED or ABANDONED strands its dependents, and each
    move is ledgered. `arrived`: `node_id` has just come under its parent, so no ancestor's
    landing carried its code, whatever its status, and each is off its target until it lands
    again. Every write that moves a node ends here, so this is also where a node left DONE,
    `node_id` included, loses its worktrees once the write commits."""
    # decisions imports this module, so importing it back at load time would be circular.
    from taskmanager.engine.decisions import strand

    node_repo = ops.node_repo
    moved: list[tuple[str, Status]] = []
    seen: set[str] = set()
    parents = [node_id] if include_self else node_repo.get_parent_ids(node_id)
    while parents and parents[0] not in seen:
        parent = node_repo.get_node(parents[0])
        if parent is None or parent.kind not in CONTAINERS:
            break
        seen.add(parent.id)
        if arrived and parent.on_target:
            parent = parent.model_copy(update={"on_target": False})
            node_repo.save_node(parent)
        children = [node_repo.get_node(c) for c in node_repo.get_children(parent.id)]
        statuses = [
            s for c in children if c is not None and isinstance(s := stored_status(c), Status)
        ]
        current = ops.snapshots.cycle(parent)
        derived = rollup(current.status, statuses)
        if derived == Status.IMPLEMENTED and not current.review and ops.nothing_to_land(parent.id):
            # Its code is on its target already, as a merge would have left it. A reviewed
            # container still takes its review, of its children's merges there, before a merge
            # that finds nothing to move.
            derived = Status.DONE
        if derived != current.status:
            node_repo.save_node(apply_cycle(parent, replace(current, status=derived)))
            moved.append((parent.id, derived))
            ops.ledger_repo.append(
                LedgerEvent(
                    actor_id=ops.actor,
                    command="rollup",
                    target_id=parent.id,
                    payload={"from": current.status, "to": derived},
                )
            )
            if derived in (Status.DEFERRED, Status.ABANDONED):
                strand(ops, parent.id, derived)
        parents = node_repo.get_parent_ids(parent.id)
    own = node_repo.get_node(node_id)
    completed = [i for i, s in moved if s == Status.DONE]
    if own is not None and stored_status(own) == Status.DONE:
        completed.append(node_id)
    # Removing a worktree cannot be rolled back, so it waits for the write to commit.
    for done in dict.fromkeys(completed):
        node_repo.db.after_commit(partial(ops.drop_worktrees, done))
    return moved


def _top(snapshot: Snapshot, node_id: str, branches: ProjectConfig, repo: str | None = None) -> str:
    """`Operations.landing_branch`, read from the snapshot."""
    root, seen = node_id, {node_id}
    while (parent := snapshot.nodes[root].parent) in snapshot.nodes and parent not in seen:
        root = parent
        seen.add(root)
    merge_on = snapshot.nodes[root].merge_on
    if merge_on:
        return merge_on
    if repo is None:
        repo = snapshot.nodes[node_id].repo
    if repo is None:
        repos = (snapshot.nodes[d].repo for d in snapshot.counted_descendants(node_id))
        repo = min(filter(None, repos), default=None)
    return branches.default_branch(repo)


def with_tops(snapshot: Snapshot, branches: ProjectConfig, repo: str | None = None) -> Snapshot:
    """`snapshot` with each node's `top` as `Operations.landing_branch(node, repo)` reads it
    under `branches`."""
    tops = {
        node_id: replace(n, top=_top(snapshot, node_id, branches, repo))
        for node_id, n in snapshot.nodes.items()
    }
    return Snapshot(nodes=tops, edges=snapshot.edges, data=snapshot.data, config=snapshot.config)


class SnapshotBuilder:
    """The whole graph as the pure rules read it, and the per-node facts display derives from.

    `build()` reads `state.db` once, through `graph_reader.read_graph`; every other method here
    but `cycle` reads only that one read's result, carried on the `Snapshot` it returned. `cycle`
    serves a single live node with no snapshot built, so it reads that node's subtree itself.
    """

    def __init__(
        self, node_repo: NodeRepository, runtime_repo: RuntimeRepository, job_repo: JobRepository
    ) -> None:
        self.node_repo = node_repo
        self.runtime_repo = runtime_repo
        self.job_repo = job_repo

    def build(self) -> Snapshot:
        data = read_graph(self.node_repo.db)
        config = self._config()
        parents: dict[str, str] = {}
        for source, target in data.relations[RelationType.CONTAINS]:
            parents.setdefault(target, source)
        nodes = {
            node_id: self._snap(node, parents.get(node_id), data, config)
            for node_id, node in data.nodes.items()
        }
        edges = data.relations[RelationType.DEPENDS_ON]
        # A container's repository is only known once its descendants are in the tree.
        draft = Snapshot(nodes=nodes, edges=edges, data=data, config=config)
        return with_tops(draft, config)

    def _config(self) -> ProjectConfig:
        return ConfigStore(self.node_repo.db.taskmanager_dir.parent).rules()

    def cycle(self, node: Node) -> Cycle:
        return cycle_of(node, self._sensitive(node), self.node_repo.get_findings(node.id))

    def _sensitive(self, node: Node) -> bool:
        """`cycle_in`'s rule, read node by node down `node`'s own subtree, never the whole graph.
        `seen` stops a corrupt CONTAINS cycle, which would otherwise hang the claim reading it."""
        pending, seen = [node], {node.id}
        config = self._config()
        while pending:
            current = pending.pop()
            files = declared_paths(node_keys(current, self.node_repo.get_verifications(current.id)))
            if is_sensitive(current, files, config):
                return True
            for child_id in self.node_repo.get_children(current.id):
                if child_id not in seen and (child := self.node_repo.get_node(child_id)):
                    seen.add(child_id)
                    pending.append(child)
        return False

    @staticmethod
    def lock_set(node_id: str, snapshot: Snapshot) -> list[LockKey]:
        """The keys a claim of this node locks, with their modes: its declared keys, or for a
        container that declares none, the union of its counted descendants' -- each path keyed to
        its own node's target_repo, so the same repo-relative path in two repositories never
        collides.

        A `staticmethod`, over the snapshot alone: `engine.selection` calls this directly, so the
        set a claim locks and the set discovery's `blocked_reason` checks are the one
        implementation, never two copies to keep in step."""
        data = snapshot.graph_data()
        node = snapshot.nodes[node_id]
        own = SnapshotBuilder._declared_keys(node_id, data)
        if own or node.kind not in CONTAINERS:
            return locked_keys(snapshot, node.repo, own)
        return union_keys(
            key
            for d in snapshot.counted_descendants(node_id)
            for key in locked_keys(
                snapshot, snapshot.nodes[d].repo, SnapshotBuilder._declared_keys(d, data)
            )
        )

    @staticmethod
    def checked_set(node_id: str, snapshot: Snapshot) -> list[LockKey]:
        """The keys a container's fix may change lines under: its counted descendants' keys plus
        any it declares itself, so a key it declares never narrows what its children own."""
        data = snapshot.graph_data()
        own = SnapshotBuilder.lock_set(node_id, snapshot)
        if snapshot.nodes[node_id].kind not in CONTAINERS:
            return own
        return union_keys(
            [
                *own,
                *(
                    key
                    for d in snapshot.counted_descendants(node_id)
                    for key in locked_keys(
                        snapshot, snapshot.nodes[d].repo, SnapshotBuilder._declared_keys(d, data)
                    )
                ),
            ]
        )

    @staticmethod
    def conflicts(keys: Iterable[LockKey], domain: str, snapshot: Snapshot) -> dict[str, Holder]:
        """Each of `keys` a live lease of another node holds a conflicting key on in `domain`, by
        `<repo>:<key>`, with that holder: the claim's own check, read from the snapshot's one bulk
        read rather than a query per call. A row of another domain never meets this step's edits
        before a container landing, so it holds nothing here."""
        data = snapshot.graph_data()
        held = [
            (lock, row_key(lock))
            for lock in data.file_locks
            if lock.domain == domain
            and (lease := data.leases.get(lock.task_id)) is not None
            and lease_alive(lease.ttl_seconds, lease.last_heartbeat, data.built_at)
        ]
        found: dict[str, Holder] = {}
        for key in keys:
            for lock, theirs in held:
                if conflicts(key, theirs):
                    found.setdefault(str(key.key), Holder(lock.task_id, theirs, lock.lock_type))
        return found

    def facts(self, node_id: str, snapshot: Snapshot) -> Facts:
        """Everything display derivation needs beyond the node's own cycle. `unmet_condition`
        is left False: conditions run through the ConditionRunner, whose result a caller folds
        in with `dataclasses.replace`."""
        data = snapshot.graph_data()
        node = data.nodes.get(node_id)
        if node is None:
            raise KeyError(node_id)
        jobs = data.jobs.get(node_id, [])
        work, decisions = waits_on(snapshot, node)
        action = next_action(cycle_in(snapshot, node))
        return Facts(
            lease=self._lease(node_id, data),
            job_needs_agent=any(
                j.kind == JobKind.MERGE and j.state == JobState.NEEDS_AGENT for j in jobs
            ),
            open_decision=bool(decisions),
            unsatisfied_edge=bool(work),
            sync_pending=any(j.kind == JobKind.SYNC for j in jobs),
            files_locked=action in _LOCKING
            and bool(
                self.conflicts(
                    self.lock_set(node_id, snapshot),
                    lock_domain(snapshot, node_id, action),
                    snapshot,
                )
            ),
            descendant_started=any(
                snapshot.status(d) not in _NOT_STARTED for d in snapshot.descendants(node_id)
            ),
        )

    @staticmethod
    def _declared_keys(node_id: str, data: GraphData) -> list[LockKey]:
        return node_keys(data.nodes.get(node_id), data.verifications.get(node_id, []))

    @staticmethod
    def _lease(node_id: str, data: GraphData) -> Literal["live", "expired", "none"]:
        lease = data.leases.get(node_id)
        if lease is None:
            return "none"
        return (
            "live"
            if lease_alive(lease.ttl_seconds, lease.last_heartbeat, data.built_at)
            else "expired"
        )

    @staticmethod
    def _busy(node_id: str, data: GraphData) -> bool:
        lease = data.leases.get(node_id)
        if lease is not None and lease_alive(
            lease.ttl_seconds, lease.last_heartbeat, data.built_at
        ):
            return True
        return any(j.state in _LIVE_JOB for j in data.jobs.get(node_id, ()))

    def _snap(
        self, node: Node, parent: str | None, data: GraphData, config: ProjectConfig
    ) -> SnapNode:
        rows = [
            v
            for v in data.verifications.get(node.id, [])
            if v.verification_type == VerificationType.TEST_COMMAND
        ]
        commands = [v.expected_pattern or v.target_path for v in rows]
        declared = declared_paths(self._declared_keys(node.id, data))
        row_break = next(
            (
                text
                for v in rows
                if (
                    text := row_refusal(
                        v.target_path, v.expected_pattern or v.target_path, declared
                    )
                )
            ),
            None,
        )
        return SnapNode(
            id=node.id,
            kind=node.kind,
            parent=parent,
            merge=node.merge,
            status=stored_status(node),
            claimed_from=node.claimed_from,
            review=node.review,
            fix=node.fix,
            repo=node.target_repo,
            writes_migration=writes_migration(declared, config.repo(node.target_repo).migrations),
            sensitive=sensitive_areas(node),
            busy=self._busy(node.id, data),
            literal_origin_main=any(names_origin_main(c) for c in commands),
            row_break=row_break,
            merge_on=None
            if (merge_on := node.frontmatter.get("merge_on")) is None
            else str(merge_on),
            merge_order=tuple(node.merge_order),
            on_target=node.on_target,
        )


class DisplayView:
    """One snapshot, and the cached condition results, that every display in one read shares.

    Conditions are read from the cache only: a reader must never wait on a condition's command.
    """

    def __init__(
        self, builder: SnapshotBuilder, cache: CacheRepository | None = None, max_age: int = 0
    ) -> None:
        self.builder = builder
        self.snapshot = builder.build()
        self.cache = cache
        self.max_age = max_age
        self._conditions = cache.all_conditions(max_age) if cache is not None else {}

    def _unmet(self, node: Node) -> bool:
        if self.cache is None:
            return False
        data = self.snapshot.graph_data()
        stages = {ConditionStage.CLAIM}
        if next_action(cycle_in(self.snapshot, node)) == Action.MERGE:
            stages.add(ConditionStage.MERGE)
        for condition in data.conditions.get(node.id, []):
            if condition.stage not in stages:
                continue
            cached = self._conditions.get((node.id, condition.idx))
            if cached is None:
                continue
            command_hash, code = cached
            if command_hash == _command_hash(condition.command) and code != 0:
                return True
        return False

    def display(self, node: Node) -> str:
        status = stored_status(node)
        if not isinstance(status, Status):
            return status.value
        try:
            facts = self.builder.facts(node.id, self.snapshot)
        except KeyError:
            # The node was read before this snapshot and left the hot databases in between.
            # Imported here: archive imports this module's callers.
            from taskmanager.engine.archive import missing_node_error

            root = self.builder.node_repo.db.taskmanager_dir.parent
            raise missing_node_error(root, node.id) from None
        facts = replace(facts, unmet_condition=self._unmet(node))
        return display_status(cycle_in(self.snapshot, node), facts).value

    def superseded_by(self, node_id: str) -> dict[str, str] | None:
        """The node now carrying `node_id`'s work and its display, or None when it is not
        superseded."""
        data = self.snapshot.graph_data()
        end = replacement(data, node_id)
        if end is None:
            return None
        return {"id": end, "status": self.display(data.nodes[end]) if end in data.nodes else ""}


def display_view(node_repo: NodeRepository) -> DisplayView:
    """What `tm` shows a reader: conditions read from the cache within `condition_ttl`."""
    db = node_repo.db
    return DisplayView(
        SnapshotBuilder(node_repo, RuntimeRepository(db), JobRepository(db)),
        CacheRepository(db),
        ConfigStore(db.taskmanager_dir.parent).project().condition_ttl,
    )


def replacement(data: GraphData, node_id: str) -> str | None:
    """The end of `node_id`'s `supersedes` chain, followed while each node on it is SUPERSEDED,
    so A superseded by B superseded by C names C. `seen` stops a cycle an import can store, and
    the walk stops at a successor the store does not hold (a cold store's pending edge)."""
    successor = {old: new for new, old in data.relations[RelationType.SUPERSEDES]}
    end, seen = node_id, {node_id}
    while (
        end in data.nodes
        and data.nodes[end].status == Status.SUPERSEDED
        and (new := successor.get(end)) is not None
        and new not in seen
    ):
        seen.add(new)
        end = new
    return None if end == node_id else end


def chain_holder(snapshot: Snapshot, node: Node) -> str | None:
    """The migration writer an implement of `node` waits behind in its repository's chain.
    Discovery holds it there as it would behind an unlanded dependency, so it reads the same."""
    if (
        node.kind == NodeKind.DECISION
        or not snapshot.nodes[node.id].writes_migration
        or next_action(cycle_in(snapshot, node)) != Action.IMPLEMENT
    ):
        return None
    return migration_holders(snapshot, node.target_repo or "").get(node.id)


def _directories_above(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)]


def lock_index(
    snapshot: Snapshot,
) -> tuple[dict[str, frozenset[LockKey]], dict[LockKey, list[str]]]:
    """Every node's lock set and, for each key, the ids of the nodes whose set holds a key
    `conflicts` says meets it, built in one pass the first time a snapshot is asked and kept for
    its life. Only keys of one path, or of a directory and a path under it, are compared."""
    if snapshot._lock_sets is None:
        sets = {nid: frozenset(SnapshotBuilder.lock_set(nid, snapshot)) for nid in snapshot.nodes}
        by_path: dict[str, list[tuple[LockKey, str]]] = {}
        for nid, keys in sets.items():
            for key in keys:
                by_path.setdefault(key.key.path, []).append((key, nid))
        below: dict[str, list[str]] = {}
        for path in by_path:
            for directory in _directories_above(path):
                if directory in by_path:
                    below.setdefault(directory, []).append(path)
        for key in {key for keys in sets.values() for key in keys}:
            path = key.key.path
            near = [path, *(d for d in _directories_above(path) if d in by_path)]
            snapshot._file_index[key] = list(
                dict.fromkeys(
                    nid
                    for p in (*near, *below.get(path, ()))
                    for theirs, nid in by_path[p]
                    if conflicts(key, theirs)
                )
            )
        snapshot._lock_sets = sets
    return snapshot._lock_sets, snapshot._file_index


def waiting_domain(snapshot: Snapshot, node: Node) -> str:
    """The domain `node`'s next locking step holds its keys in: the one its fix gives when that is
    its next step, else its implement's."""
    action = next_action(cycle_in(snapshot, node))
    return lock_domain(snapshot, node.id, action if action in _LOCKING else Action.IMPLEMENT)


def lock_peers(snapshot: Snapshot, node: Node, domain: str | None = None) -> list[str]:
    """The nodes other than `node` holding a key that conflicts with one of its own, on the branch
    `node`'s edits land on: a node of another domain meets `node` only at a later container
    landing, which holds neither. A holder's domain is its implement's, which its fix shares."""
    sets, index = lock_index(snapshot)
    domain = domain if domain is not None else waiting_domain(snapshot, node)
    near = dict.fromkeys(nid for key in sets[node.id] for nid in index.get(key, ()))
    return [
        nid
        for nid in near
        if nid != node.id and lock_domain(snapshot, nid, Action.IMPLEMENT) == domain
    ]


def file_holders(snapshot: Snapshot, node: Node) -> list[str]:
    """The started nodes an implement or fix of `node` waits behind because they declare one of
    its files: a branch cut before their code reaches one `node` builds on misses their change to
    it. A lease locks the files only while its step runs, so this holds through review and landing."""
    if next_action(cycle_in(snapshot, node)) not in _LOCKING:
        return []
    # A fix claims a node that already holds its files, and a container's subtree is its own work.
    own = {node.id, *snapshot.descendants(node.id)}
    return started_holders(snapshot, node.id, set(lock_peers(snapshot, node)) - own)


def started_holders(snapshot: Snapshot, node_id: str, candidates: Iterable[str]) -> list[str]:
    """Those of `candidates` whose code `node_id` has not seen land: started tasks, their branch
    not set aside, not yet on a branch `node_id` builds on. The one test a waiting node's hold and
    a step's mid-work declaration both apply."""
    return sorted(
        other.id
        for other in (snapshot.nodes[nid] for nid in candidates)
        # A container's lock set is its children's files, so its children answer for them.
        if other.kind not in CONTAINERS
        and other.status != Status.READY
        # Code parked on a branch that was set aside never reaches a target, so it holds nothing.
        and not any(snapshot.status(x) in EXITS for x in merge_chain(snapshot, other.id))
        and not satisfied(snapshot, node_id, other.id)
    )


def key_holders(
    snapshot: Snapshot, node_id: str, domain: str, keys: Iterable[LockKey]
) -> list[tuple[LockKey, str, LockKey]]:
    """For each of `keys`, each started node in `domain` whose lock set holds a key `conflicts`
    says meets it, as (wanted key, holder id, holder's key), the keys as `lock_index` keys them."""
    sets, _ = lock_index(snapshot)
    mine = locked_keys(snapshot, snapshot.nodes[node_id].repo, keys)
    meets = [
        (nid, key, theirs)
        for nid, held in sets.items()
        if nid != node_id and lock_domain(snapshot, nid, Action.IMPLEMENT) == domain
        for key in mine
        for theirs in held
        if conflicts(key, theirs)
    ]
    started = set(started_holders(snapshot, node_id, {nid for nid, _, _ in meets}))
    return [(key, nid, theirs) for nid, key, theirs in meets if nid in started]


def children_holders(snapshot: Snapshot, node: Node) -> list[str]:
    """A container's unfinished counted children, when every one of them waits: the work they wait
    on, once each, else none. The siblings they wait on are left out of the answer: the first of a
    chain of siblings waits on nothing, so a container is held only by outside work."""
    if node.kind not in CONTAINERS:
        return []
    data = snapshot.graph_data()
    unfinished = [
        c for c in snapshot.children(node.id) if snapshot.status(c) not in EXITS | {Status.DONE}
    ]
    held: list[str] = []
    for child in unfinished:
        work = [w.holder for w in base_waits(snapshot, data.nodes[child])[0]]
        if not work:
            return []
        held += [h for h in work if h not in held]
    inside = set(snapshot.descendants(node.id))
    return [h for h in held if h not in inside]


def landing_next(snapshot: Snapshot, node: Node) -> bool:
    """Whether `node`'s next step is its landing: a merge to claim, or a landing job parked for
    an agent to take over."""
    jobs = snapshot.graph_data().jobs.get(node.id, [])
    if any(j.kind == JobKind.MERGE and j.state == JobState.NEEDS_AGENT for j in jobs):
        return True
    return next_action(cycle_in(snapshot, node)) == Action.MERGE


def _net_waits(snapshot: Snapshot, node: Node) -> tuple[list[str], list[str]]:
    """`base_waits` as node ids, a released hold left out."""
    base, decisions = base_waits(snapshot, node)
    freed = released_waits(snapshot).get(node.id)
    return [
        w.holder for w in base if freed is None or w.holder != freed.holder or w.kind != "hold"
    ], decisions


def waits_on(snapshot: Snapshot, node: Node) -> tuple[list[str], list[str]]:
    """The work `node` waits to see landed and the open decisions it waits on, its containers'
    edges and its migration chain included: every reason its display blocks on, by name."""
    work, decisions = _net_waits(snapshot, node)
    closing = closes_knot(snapshot, node)
    if closing is not None:
        work = [*work, *(t for t in closing[0] if t not in work)]
    return work, decisions


def _claimed_copy(snapshot: Snapshot, node: Node) -> Snapshot:
    """`snapshot` with `node` at the status its next claim gives it, as `next_step` builds it."""
    claimed = claim(cycle_in(snapshot, node))
    started = replace(
        snapshot.nodes[node.id], status=claimed.status, claimed_from=claimed.claimed_from
    )
    return replace(snapshot, nodes={**snapshot.nodes, node.id: started})


def _start_waits(snapshot: Snapshot, node: Node) -> dict[str, str]:
    """The waits a start of `node` would add: each READY task whose files meet `node`'s and that
    `node`'s landing has yet to satisfy, mapped to the node whose landing ends its wait. Only a
    node sharing a file with a READY task or writing a migration can add any."""
    if node.kind in CONTAINERS or next_action(cycle_in(snapshot, node)) != Action.IMPLEMENT:
        return {}
    added: dict[str, str] = {}
    for nid in sorted(lock_peers(snapshot, node)):
        other = snapshot.nodes[nid]
        if (
            other.kind not in CONTAINERS
            and other.status == Status.READY
            and not satisfied(snapshot, nid, node.id)
        ):
            added[nid] = meeting(snapshot, nid, node.id)
    if snapshot.nodes[node.id].writes_migration:
        after = _claimed_copy(snapshot, node)
        for writer, holder in migration_holders(after, node.target_repo or "").items():
            if holder == node.id and snapshot.nodes[writer].status == Status.READY:
                added.setdefault(writer, meeting(snapshot, writer, node.id))
    return added


def closes_knot(
    snapshot: Snapshot, node: Node, starting: Collection[str] = ()
) -> tuple[list[str], list[str]] | None:
    """The READY tasks a start of `node` would make wait on it and the cycle those waits would
    close, each id followed by the node it waits on and the first repeated at the end; None when
    the start closes none. `starting` names nodes a wave has already decided to start: their waits
    count as held, so two starts that are harmless alone cannot close a cycle together."""
    if node.kind == NodeKind.DECISION or node.id not in snapshot.nodes:
        return None
    if _net_waits(snapshot, node)[0]:
        return None
    added: dict[str, str] = {}
    nodes = snapshot.graph_data().nodes
    for starter in (*(s for s in starting if s in nodes), node.id):
        for waiter, met in _start_waits(snapshot, nodes[starter]).items():
            if waiter not in starting:
                added.setdefault(waiter, met)
    if not added:
        return None
    graph = {nid: set(on) for nid, on in net_graph(snapshot).items()}
    for starter in (*starting, node.id):
        if starter in graph:
            graph[starter] = set()
    for waiter, met in added.items():
        graph.setdefault(waiter, set()).add(met)
    loops = {w: path for w in sorted(added) if (path := _shortest_path(graph, added[w], w))}
    if not loops:
        return None
    first = next(iter(loops))
    return list(loops), [first, *loops[first]]


def _shortest_path(graph: dict[str, set[str]], start: str, goal: str) -> list[str] | None:
    """The fewest-step path from `start` to `goal` along `graph`, both included; None when
    `goal` is out of reach."""
    came: dict[str, str | None] = {start: None}
    frontier = [start]
    while frontier:
        following: list[str] = []
        for current in frontier:
            if current == goal:
                path = [current]
                while (previous := came[path[-1]]) is not None:
                    path.append(previous)
                return path[::-1]
            for succ in sorted(graph.get(current, ())):
                if succ not in came:
                    came[succ] = current
                    following.append(succ)
        frontier = following
    return None


def _hold_key(snapshot: Snapshot, waiter: str, holder: str) -> str:
    """The first of `waiter`'s keys that meets one of `holder`'s, the one a hold is named by."""
    sets, _ = lock_index(snapshot)
    meeting_keys = sorted(
        str(key.key)
        for key in sets[waiter]
        if any(conflicts(key, theirs) for theirs in sets[holder])
    )
    return meeting_keys[0] if meeting_keys else ""


def base_waits(snapshot: Snapshot, node: Node) -> tuple[list[Wait], list[str]]:
    """The waits the graph itself holds on `node`, each with its kind, before any a start of
    `node` would add and before a released hold is taken out."""
    if node.id not in snapshot.nodes or node.kind == NodeKind.DECISION:
        return [], []
    # Read only for a node with a landing edge of its own: the cycle costs a subtree walk.
    landing = any(source == node.id for source, _ in snapshot.graph_data().landing_edges)
    edges = [
        d
        for d in snapshot.inherited_edges(node.id, landing=landing and landing_next(snapshot, node))
        if d in snapshot.nodes
    ]
    decisions = [d for d in edges if snapshot.nodes[d].kind == NodeKind.DECISION]
    work = [
        Wait(d, "edge") for d in edges if d not in decisions and not satisfied(snapshot, node.id, d)
    ]
    holder = chain_holder(snapshot, node)
    if holder is not None and all(w.holder != holder for w in work):
        work.append(Wait(holder, "chain"))
    work += [
        Wait(h, "hold", _hold_key(snapshot, node.id, h))
        for h in file_holders(snapshot, node)
        if all(w.holder != h for w in work)
    ]
    work += [
        Wait(h, "children")
        for h in children_holders(snapshot, node)
        if all(w.holder != h for w in work)
    ]
    return work, [d for d in decisions if snapshot.status(d) == DecisionStatus.OPEN]


def phase_of(node: Node) -> str | None:
    status = stored_status(node)
    return phase(status).value if isinstance(status, Status) else None


_NO_WAITS = IN_STEP | EXITS | ON_TARGET


def wait_graph(snapshot: Snapshot) -> dict[str, set[str]]:
    """For each node the lifecycle can read, the nodes whose landing it waits for: the meeting
    node of each work entry `base_waits` names, and a container's counted children not yet
    complete. A node in a step, or finished, waits on nothing, so only held nodes sit in a knot."""
    if snapshot._waits is None:
        waits: dict[str, set[str]] = {}
        labelled: dict[str, list[Wait]] = {}
        for nid, node in snapshot.graph_data().nodes.items():
            if node.kind == NodeKind.DECISION:
                continue
            if node.status in _NO_WAITS:
                waits[nid] = set()
                continue
            try:
                work, _ = base_waits(snapshot, node)
            except LifecycleError:
                continue
            met = [replace(w, holder=meeting(snapshot, nid, w.holder)) for w in work]
            if node.kind in CONTAINERS:
                met += [
                    Wait(c, "children")
                    for c in snapshot.children(nid)
                    if snapshot.status(c) not in SET_ASIDE | {Status.DONE}
                ]
            labelled[nid] = [w for w in met if w.holder != nid]
            waits[nid] = {w.holder for w in labelled[nid]}
        snapshot._waits = {nid: {t for t in on if t in waits} for nid, on in waits.items()}
        snapshot._knots = _components(snapshot._waits)
        for knot in snapshot._knots:
            for nid in knot:
                snapshot._cycles[nid] = _shortest_cycle(snapshot._waits, nid, knot)
        snapshot._released = {
            r.waiter: r for r in released_holds(snapshot._knots, labelled, _offer_order(snapshot))
        }
    return snapshot._waits


def _offer_order(snapshot: Snapshot) -> list[str]:
    """The nodes in the order discovery offers them: a fix before an implement, then by priority
    and id."""

    def rank(node: Node) -> tuple[int, int, str]:
        action = next_action(cycle_in(snapshot, node))
        return (1 if action == Action.FIX else 3, -node.priority, node.id)

    nodes = snapshot.graph_data().nodes
    return [n.id for n in sorted((nodes[nid] for nid in set().union(*snapshot._knots)), key=rank)]


def released_waits(snapshot: Snapshot) -> dict[str, Release]:
    """The hold each wait cycle lets go of, by the node it frees: the same answer in discovery,
    in a claim and in the web, since it reads only the snapshot's graph."""
    wait_graph(snapshot)
    return snapshot._released


def release_text(release: Release) -> str:
    return (
        f"hold on {release.holder} ({release.key}) released: "
        f"wait cycle {' -> '.join(release.cycle)}"
    )


def net_graph(snapshot: Snapshot) -> dict[str, set[str]]:
    """`wait_graph` without the released holds: what the nodes wait on once the cycles are broken."""
    return {
        nid: on - ({r.holder} if (r := snapshot._released.get(nid)) is not None else set())
        for nid, on in wait_graph(snapshot).items()
    }


def wait_knots(snapshot: Snapshot) -> list[frozenset[str]]:
    """The groups of more than one node that wait on one another, by smallest id."""
    wait_graph(snapshot)
    return list(snapshot._knots)


def knot_cycle(snapshot: Snapshot, node_id: str) -> list[str] | None:
    """The shortest cycle through `node_id` inside its knot, each id followed by the node it
    waits on and the first repeated at the end; None outside a knot."""
    wait_graph(snapshot)
    cycle = snapshot._cycles.get(node_id)
    return None if cycle is None else list(cycle)


def knot_hash(knot: Collection[str]) -> str:
    return sha256(",".join(sorted(knot)).encode()).hexdigest()[:12]


def cycle_text(cycle: Sequence[str]) -> str:
    return " <- ".join(cycle)


def with_cycle(snapshot: Snapshot, node_id: str, reason: str) -> str:
    """`reason`, and the cycle `node_id` sits in when it sits in one; a reason that names a
    cycle already is left as it is."""
    cycle = knot_cycle(snapshot, node_id)
    if cycle is None or "; wait cycle " in reason:
        return reason
    knot = next(k for k in snapshot._knots if node_id in k)
    return f"{reason}; wait cycle {knot_hash(knot)}: {cycle_text(cycle)}"


def _components(graph: dict[str, set[str]]) -> list[frozenset[str]]:
    """Tarjan's strongly connected components of more than one node, iteratively, so a long
    chain of waits never meets the recursion limit."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[frozenset[str]] = []
    for root in sorted(graph):
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(sorted(graph[root])))]
        while work:
            node, successors = work[-1]
            advanced = False
            for succ in successors:
                if succ not in index:
                    index[succ] = low[succ] = len(index)
                    stack.append(succ)
                    on_stack.add(succ)
                    work.append((succ, iter(sorted(graph[succ]))))
                    advanced = True
                    break
                if succ in on_stack:
                    low[node] = min(low[node], index[succ])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                members = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    members.append(member)
                    if member == node:
                        break
                if len(members) > 1:
                    found.append(frozenset(members))
    return sorted(found, key=min)


def _shortest_cycle(graph: dict[str, set[str]], start: str, knot: frozenset[str]) -> list[str]:
    """Breadth first from `start` back to itself, inside `knot`."""
    came: dict[str, str] = {}
    frontier = [start]
    while frontier:
        following: list[str] = []
        for node in frontier:
            for succ in sorted(graph[node] & knot):
                if succ == start:
                    path = [node]
                    while path[-1] != start:
                        path.append(came[path[-1]])
                    return [*reversed(path), start]
                if succ not in came:
                    came[succ] = node
                    following.append(succ)
        frontier = following
    return [start]
