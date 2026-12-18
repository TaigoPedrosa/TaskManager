import logging
import re
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Self

from taskmanager.core.enums import (
    CONTAINERS,
    LedgerCommand,
    NodeKind,
)
from taskmanager.core.lockscope import declared_paths
from taskmanager.core.models import (
    Lease,
    LedgerEvent,
    Node,
    NodeVerification,
)
from taskmanager.core.status import (
    IN_STEP,
    ON_TARGET,
    SET_ASIDE,
    Action,
    JobState,
    Merge,
    Status,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository, node_keys
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.chains import TOP, landing_target
from taskmanager.engine.config import ConfigStore, ProjectConfig, moved_defaults
from taskmanager.engine.cuts import CutOwner, cut_alive
from taskmanager.engine.git import GitManager
from taskmanager.engine.selection import ordered_repos
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    is_sensitive,
    node_busy,
    with_tops,
)
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.engine.validation import moved_tops, retargets, reviewed_ancestor, validate
from taskmanager.engine.verification import (
    VerificationEngine,
    VerificationResult,
)

_log = logging.getLogger(__name__)

# The section a project bootstraps once and every `tm guide` overlay hangs off; `section set`
# points a user here when they try to write to it before it exists.
GUIDE_NODE = "guide"


def is_owed_key(section_key: str) -> bool:
    return section_key.strip().lower() == "owed"


def owed_refusal(node_id: str) -> str:
    return (
        "`owed` is not a section tm keeps: register the owed work as its own spec, plan or "
        f"task (with `tm import`) whose `depends_on` names {node_id}, so it waits on {node_id} "
        "instead of hiding in its text. Nothing was written."
    )


def lease_live(lease: Lease) -> bool:
    if lease.ttl_seconds is None:
        # Parked for an agent: never expires until someone takes it.
        return True
    return (datetime.now(tz=UTC) - lease.last_heartbeat).total_seconds() <= lease.ttl_seconds


class OperationError(ValueError):
    """A refusal a user can act on; its message is shown verbatim by the CLI and the web."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


MERGE_REFUSAL = "merge is parent or spec; main is now spec"

# A node id becomes a worktree directory, a `tm/<id>` ref and one web path segment, so a slug is
# one plain path component: no separator, no leading dot or dash, no `..`.
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def check_slug(slug: str) -> None:
    if _SLUG_RE.fullmatch(slug) is None or ".." in slug:
        raise OperationError(
            f"slug {slug!r} must start with a letter or digit, hold only letters, digits, "
            "'.', '_' and '-', and never '..'",
            400,
        )


def _merge_on(merge_on: str | None) -> dict[str, Any]:
    # merge_on lives in frontmatter, where the write's own check reads it and refuses it off a spec.
    return {} if merge_on is None else {"merge_on": merge_on}


def parse_merge(value: str) -> Merge:
    """Every merge value a user writes, through import, the CLI or the web, is read here."""
    try:
        return Merge(value)
    except ValueError:
        raise OperationError(MERGE_REFUSAL) from None


def child_defaults(
    child: Node,
    parent: Node | None,
    verifications: Sequence[NodeVerification] = (),
    *,
    config: ProjectConfig,
    review: bool | None = None,
    fix: bool | None = None,
    merge: Merge | None = None,
    parentless: bool = False,
) -> Node:
    """`child` carrying each review, fix and merge flag its write states, and a default for each
    one it leaves out. `parent` is the nearest reviewed ancestor: its one review reads what lands
    on its branch, so a child under it lands there with no review of its own unless it is
    sensitive; anywhere else a task or a spec reviews and fixes itself and a plan does neither.
    Every child lands on its parent's branch, so a container's landing is the one commit its
    target gains; a `parentless` node has no parent branch and lands on its target."""
    if parent is None or not parent.review:
        own = child.kind in (NodeKind.TASK, NodeKind.SPEC)
        merges_on = Merge.SPEC if parentless else Merge.PARENT
    else:
        files = declared_paths(node_keys(child, list(verifications)))
        own, merges_on = is_sensitive(child, files, config), Merge.PARENT
    return child.model_copy(
        update={
            "review": own if review is None else review,
            "fix": own if fix is None else fix,
            "merge": merges_on if merge is None else merge,
        }
    )


# Refusals that conflict with the tree's current state rather than with the request itself.
_CONFLICT_RULES = frozenset({4, 6, 7, 8, 13})


class GitBranchFacts:
    """What the write rules need to know about a node's branches, read from git.

    A branch's recorded base is where it forks from its current landing target, so a new
    target keeps the base exactly when the branch forks from the new target at the same commit.
    """

    def __init__(
        self, root: Path, node_repo: NodeRepository, tree: Snapshot, only: str | None = None
    ) -> None:
        self.root = root
        self.node_repo = node_repo
        self.tree = tree
        # One repository's clone alone, for a tree whose tops were read in that repository.
        self.only = only

    @cached_property
    def _branches(self) -> ProjectConfig:
        return ConfigStore(self.root).branches()

    def _branch(self, node_id: str) -> str:
        node = self.node_repo.get_node(node_id)
        return node.branch if node is not None and node.branch else f"tm/{node_id}"

    def _repos(self, node_id: str) -> list[tuple[str | None, Path]]:
        ids = [node_id, *self.tree.descendants(node_id)] if node_id in self.tree.nodes else []
        names = sorted(
            {repo for i in ids if (snap := self.tree.nodes.get(i)) and (repo := snap.repo)}
        )
        dirs: list[tuple[str | None, Path]] = [
            (name, self.root / name) for name in names if self.only in (None, name)
        ]
        if not names and self.only is None:
            dirs = [(None, self.root)]
        return [(name, d) for name, d in dirs if (d / ".git").exists()]

    @staticmethod
    def _git(repo: Path, *args: str) -> str | None:
        res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
        return res.stdout.strip() if res.returncode == 0 else None

    def _has(self, repo: Path, ref: str) -> bool:
        return self._git(repo, "rev-parse", "--verify", "--quiet", ref) is not None

    def _ref(self, name: str | None, repo: Path, target: str, top: str) -> str:
        # A container branch not yet cut in this repository would be cut from its own base, and
        # a top branch not yet on its remote from its repository's default branch.
        while not target.startswith(TOP):
            branch = self._branch(target)
            if self._has(repo, f"refs/heads/{branch}"):
                return branch
            target = landing_target(self.tree, target)
        remote = self._branches.remote(name)
        default = self._branches.default_branch(name)
        tops = (gitops.tracking(remote, top), gitops.tracking(remote, default))
        return next((ref for ref in tops if self._has(repo, ref)), top)

    def branch_exists(self, node_id: str) -> bool:
        ref = f"refs/heads/{self._branch(node_id)}"
        return any(self._has(repo, ref) for _name, repo in self._repos(node_id))

    def base_matches(self, node_id: str, new_target: str, new_top: str) -> bool:
        branch = self._branch(node_id)
        current = landing_target(self.tree, node_id)
        top = self.tree.nodes[node_id].top
        for name, repo in self._repos(node_id):
            if not self._has(repo, f"refs/heads/{branch}"):
                continue
            recorded = self._git(repo, "merge-base", branch, self._ref(name, repo, current, top))
            proposed = self._git(
                repo, "merge-base", branch, self._ref(name, repo, new_target, new_top)
            )
            if recorded is None or recorded != proposed:
                return False
        return True


class _Discard(Exception):
    """Ends a transaction that passed every rule without committing it."""


class RecutBranches:
    """Branch facts that accept a branch cut from the old landing target when its node has not
    started landing, and name it: the caller sets it aside in the write that moves the target."""

    def __init__(self, facts: GitBranchFacts) -> None:
        self.facts = facts
        self.stale: list[str] = []

    def branch_exists(self, node_id: str) -> bool:
        return self.facts.branch_exists(node_id)

    def base_matches(self, node_id: str, new_target: str, new_top: str) -> bool:
        if self.facts.base_matches(node_id, new_target, new_top):
            return True
        if self.facts.tree.nodes[node_id].status in _KEEPS_BRANCH:
            return False
        self.stale.append(node_id)
        return True


_KEEPS_BRANCH = IN_STEP | ON_TARGET | {Status.SUPERSEDED}


@contextmanager
def validated_write(
    node_repo: NodeRepository,
    snapshots: SnapshotBuilder,
    touched: set[str],
    prefix: str = "Nothing changed: ",
    restoring: bool = False,
    inspect: Callable[[Snapshot], None] | None = None,
    recut: Callable[[list[str]], Callable[[], None]] | None = None,
) -> Iterator[None]:
    """One transaction whose result is checked against every write rule before it commits.

    The writes run first so the check reads the tree they produce; a refusal raises inside the
    transaction, which rolls every write back. With `inspect`, the tree that passed the rules is
    handed to it and the transaction rolls back instead of committing. With `recut`, a branch cut
    from the old landing target is handed to it once the write passes, and the function it returns
    puts those branches back when the transaction does not commit.
    """
    root = node_repo.db.taskmanager_dir.parent
    undo: Callable[[], None] = _unchanged
    try:
        with node_repo.transaction():
            before = snapshots.build()
            yield
            after = snapshots.build()
            scope = {n for n in touched if n in after.nodes}
            for node_id in list(scope):
                scope.update(after.children(node_id))
            facts = GitBranchFacts(root, node_repo, before)
            recutting = RecutBranches(facts) if recut is not None else None
            refusals = validate(before, after, scope, recutting or facts, root, restoring)
            if refusals:
                code = 409 if any(r.rule in _CONFLICT_RULES for r in refusals) else 400
                raise OperationError(prefix + "; ".join(r.message for r in refusals), code)
            if recut is not None and recutting is not None and recutting.stale:
                undo = recut(recutting.stale)
            if inspect is not None:
                inspect(after)
                raise _Discard
    except _Discard:
        undo()
    except BaseException:
        undo()
        raise


def _unchanged() -> None:
    return None


@dataclass(frozen=True)
class VerifiedSet:
    """One task's rows as `verify_all` ran them, and the seconds the set took."""

    node_id: str
    results: list[VerificationResult]
    seconds: float

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def cached(self) -> int:
        return sum(r.cached for r in self.results)

    @property
    def shared(self) -> int:
        return sum(r.shared is not None for r in self.results)


class OperationsCore:
    def __init__(
        self,
        node_repo: NodeRepository,
        runtime_repo: RuntimeRepository,
        ledger_repo: LedgerRepository,
        verification_engine: VerificationEngine,
        job_repo: JobRepository,
        actor: str = "cli",
    ) -> None:
        self.node_repo = node_repo
        self.runtime_repo = runtime_repo
        self.ledger_repo = ledger_repo
        self.verification_engine = verification_engine
        self.job_repo = job_repo
        self.actor = actor
        self.snapshots = SnapshotBuilder(node_repo, runtime_repo, job_repo)

    def with_actor(self, actor: str) -> Self:
        return type(self)(
            self.node_repo,
            self.runtime_repo,
            self.ledger_repo,
            self.verification_engine,
            self.job_repo,
            actor=actor,
        )

    def _project_root(self) -> Path:
        return self.node_repo.db.taskmanager_dir.parent

    def rules(self) -> ProjectConfig:
        return ConfigStore(self._project_root()).rules()

    def _checked(
        self,
        touched: set[str],
        recut: Callable[[list[str]], Callable[[], None]] | None = None,
    ) -> Any:
        return validated_write(self.node_repo, self.snapshots, touched, recut=recut)

    @staticmethod
    def _refuse_fix_without_review(node: Node) -> None:
        # The column CHECK would fire before the snapshot check could explain it.
        if node.fix and not node.review:
            raise OperationError(
                f"{node.id}: fix needs review: a rejection is fixed by the node that was "
                "reviewed; turn review on or fix off",
                400,
            )

    def refuse_leased_brief(
        self,
        node_id: str,
        token: str | None,
        agent: str | None = None,
        actions: tuple[Action, ...] = (Action.IMPLEMENT, Action.FIX),
    ) -> None:
        """The brief an implement or fix agent holds changes only through that claim: a write
        to it without the claim's token, or under another agent's name, is refused while the
        lease lives."""
        lease = self.runtime_repo.get_lease(node_id)
        if lease is None or lease.action not in actions or not lease_live(lease):
            return
        if token == lease.token and agent in (None, lease.agent_id):
            self.runtime_repo.heartbeat(node_id)
            return
        raise OperationError(
            f"{node_id} is held by {lease.agent_id} for {lease.action.value}: its brief changes "
            "only with that claim's --token (pass --agent <name> --token <token>), "
            "or after the step ends",
            409,
        )

    def busy(self, node_id: str) -> bool:
        return node_busy(self.runtime_repo, self.job_repo, node_id)

    # Where a node lands, read the same way by claims, landing and the rollup's completion.

    def branch_of(self, node_id: str) -> str:
        node = self.node_repo.get_node(node_id)
        return (node.branch if node is not None else None) or f"tm/{node_id}"

    def landing_branch(self, node_id: str, repo: str | None = None) -> str:
        """The branch `node_id`'s chain lands on at the top: its spec's `merge_on`, else
        `repos.<repo>.default_branch` for `repo`, or with none named, for the node's own
        repository: its target_repo, else a container's first repository by name."""
        root, seen = node_id, {node_id}
        while (parents := self.node_repo.get_parent_ids(root)) and parents[0] not in seen:
            root = parents[0]
            seen.add(root)
        spec = self.node_repo.get_node(root)
        merge_on = spec.frontmatter.get("merge_on") if spec is not None else None
        if merge_on:
            return str(merge_on)
        return self.default_branch(self._own_repo(node_id, repo))

    def _own_repo(self, node_id: str, repo: str | None) -> str | None:
        """`repo`, or with none named, the node's own: its target_repo, else a container's first
        repository by name."""
        if repo is not None:
            return repo
        node = self.node_repo.get_node(node_id)
        own = node.target_repo if node is not None else None
        return own or min(self.repos_of(node_id), default=None)

    def default_branch(self, repo: str | None) -> str:
        return ConfigStore(self._project_root()).branches().default_branch(repo)

    def remote(self, repo: str | None) -> str | None:
        """`repos.<repo>.remote` when `repos.<repo>.push` is on, else None: every push and
        remote-tracking ref reads the remote here.
        A remote set in the config that `repo` does not have is refused naming the key; the
        default is not checked, and a clone without it fails on its missing ref."""
        root = self._project_root()
        branches = ConfigStore(root).branches()
        config = branches.repo(repo)
        if "remote" in config.model_fields_set:
            missing = gitops.missing_remote(root / (repo or "."), repo, config.remote)
            if missing is not None:
                raise OperationError(missing, 409)
        return branches.remote(repo)

    def top_ref(self, repo: str | None, branch: str) -> str:
        """Where a top branch is read in `repo`: `<remote>/<branch>`, or the local branch in a
        repository with no remote."""
        return gitops.tracking(self.remote(repo), branch)

    def check_default_branches(self, before: ProjectConfig, after: ProjectConfig) -> None:
        """Refuses moving a repository's default branch from `before` to `after` where the same
        move through a spec's `merge_on` is refused: a branch cut there that would land on the new
        one from another base (rule 4, read per repository), a check naming `origin/main` moved
        off it (rule 5), or a wait drawn across targets (rule 13)."""
        root, tree = self._project_root(), self.snapshots.build()
        refusals = []
        for repo in moved_defaults(before, after):
            old = with_tops(tree, before, repo)
            facts = GitBranchFacts(root, self.node_repo, old, only=repo)
            refusals += retargets(old, with_tops(tree, after, repo), facts)
        refusals += moved_tops(with_tops(tree, before), with_tops(tree, after))
        if refusals:
            raise OperationError("Nothing changed: " + "; ".join(r.message for r in refusals), 409)

    def landing_parent(self, node_id: str) -> str | None:
        """The parent whose branch `node_id` lands on, or None when it lands at the top."""
        node = self.node_repo.get_node(node_id)
        parents = self.node_repo.get_parent_ids(node_id)
        return parents[0] if node is not None and node.merge == Merge.PARENT and parents else None

    def target_of(self, node_id: str, repo: str | None = None) -> str:
        """The branch `node_id` lands on: its parent's branch, or its chain's top branch."""
        parent = self.landing_parent(node_id)
        return self.branch_of(parent) if parent else self.landing_branch(node_id, repo)

    def target_ref(self, node_id: str, repo: str | None = None) -> str:
        """The ref `node_id`'s landing target is read at: a top branch through `top_ref`;
        container branches are local refs in the shared clones."""
        parent = self.landing_parent(node_id)
        if parent:
            return self.branch_of(parent)
        own = self._own_repo(node_id, repo)
        return self.top_ref(own, self.landing_branch(node_id, own))

    def counted_descendants(self, node_id: str) -> list[str]:
        """The descendants a container still counts: a set-aside node never lands, so neither it
        nor anything under it adds a repository, a lock or a verification to the container's."""
        found: list[str] = []
        frontier = self.node_repo.get_children(node_id)
        while frontier:
            child = frontier.pop(0)
            node = self.node_repo.get_node(child)
            if node is None or node.status in SET_ASIDE:
                continue
            found.append(child)
            frontier.extend(self.node_repo.get_children(child))
        return found

    def repos_of(self, node_id: str, repo_order: Sequence[str] = ()) -> list[str]:
        """A task's target repository; a container's, the repositories of its counted
        descendants in landing order (`merge_order`, then `repo_order`, then by name).

        Reads the node and its descendants straight from `node_repo` rather than through a built
        `Snapshot`: a single live claim or landing needs one node's repos, never the whole
        graph's. `engine.selection.repos_of` answers the same question in bulk, over a snapshot
        already built for a whole wave; the two share `ordered_repos` for the ordering itself."""
        node = self.node_repo.get_node(node_id)
        if node is None:
            return []
        if node.kind not in CONTAINERS:
            return [node.target_repo] if node.target_repo else []
        found = {
            child.target_repo
            for d in self.counted_descendants(node_id)
            if (child := self.node_repo.get_node(d)) is not None and child.target_repo
        }
        return ordered_repos(found, node.merge_order, repo_order)

    def nothing_to_land(self, container_id: str) -> bool:
        """True when the container's branch changes nothing against its landing target in every
        repository its counted tasks name. No repository named, a git error, or a repository
        not cloned here reads as a change: nothing then proves the code is on its target."""
        repos = self.repos_of(container_id)
        branch = self.branch_of(container_id)
        root = self._project_root()
        return bool(repos) and all(
            (root / repo / ".git").exists()
            and (
                not gitops.rev_parse(root / repo, f"refs/heads/{branch}")
                or gitops.diff_quiet(root / repo, self.target_ref(container_id, repo), branch)
            )
            for repo in repos
        )

    def drop_worktrees(self, node_id: str) -> None:
        """A completed node's code is on its target, so the worktrees its steps worked in go.
        Its branch stays: a later sync reads it as the carrier of that code. A worktree holding
        uncommitted work stays and is logged; the codegraph index a claim seeded is not work."""
        # Set-aside nodes count here: a container whose children were all superseded still
        # holds the worktrees its steps cut in their repositories.
        repos: set[str] = set()
        frontier = [node_id]
        while frontier:
            current = frontier.pop()
            node = self.node_repo.get_node(current)
            if node is not None and node.target_repo:
                repos.add(node.target_repo)
            frontier.extend(self.node_repo.get_children(current))
        branch, root = self.branch_of(node_id), self._project_root()
        top = self.node_repo.get_node(node_id)
        container = top is not None and top.kind in CONTAINERS
        # ponytail: one `git worktree list` per completed node and repository; list each
        # repository once per commit if restoring a large estate into clones gets slow.
        for repo in sorted(repos):
            # A restored estate need not have every repository cloned.
            if not (root / repo / ".git").exists():
                continue
            try:
                worktree = GitManager(root / repo).find_worktree(branch)
                if worktree is None:
                    continue
                dropped = gitops.drop_worktree(
                    root / repo,
                    worktree,
                    keep_work=True,
                    alive=self.cut_alive,
                    rmdir_parent=container,
                )
            except (subprocess.CalledProcessError, OSError) as exc:
                detail = getattr(exc, "stderr", None) or exc
                _log.warning("kept the worktree of %s in %s: %s", node_id, repo, detail)
                continue
            if dropped.startswith("kept: "):
                _log.warning(
                    "kept the worktree of %s in %s: %s", node_id, repo, dropped[len("kept: ") :]
                )

    def cut_alive(self, owner: CutOwner) -> bool:
        """Whether the lease or running landing job that cut a worktree still exists."""
        tokens = {lease.token for lease in self.runtime_repo.list_leases()}
        running = {j.id: j.pid for j in self.job_repo.list_jobs(states={JobState.RUNNING})}
        return cut_alive(owner, tokens, running)

    def _ledger(
        self,
        command: LedgerCommand | str,
        target_id: str | None = None,
        payload: dict[str, Any] | None = None,
        diff: dict[str, Any] | None = None,
    ) -> None:
        self.ledger_repo.append(
            LedgerEvent(
                actor_id=self.actor,
                command=command,
                target_id=target_id,
                payload=payload or {},
                diff=diff or {},
            )
        )

    @staticmethod
    def _validate_priority(priority: int) -> None:
        if not 1 <= priority <= 100:
            raise OperationError("priority is 1-100", 400)

    def _reviewed_parent(self, parent: Node) -> Node | None:
        if parent.review:
            return parent
        ancestor = reviewed_ancestor(self.node_repo, parent.id)
        return None if ancestor is None else self.node_repo.get_node(ancestor)

    def _new_id(self, explicit: str | None, auto_prefix: str) -> str:
        """The id a new node takes: `explicit`, refused when taken, else the first free
        `<auto_prefix><n>`. An id held in archive.db is taken. Every add calls this inside its
        write transaction, so a concurrent add cannot pick the same id and `save_node` cannot
        upsert over the other's node."""
        # Imported here: archive.py raises this module's OperationError.
        from taskmanager.engine.archive import archived_owner

        if explicit is not None:
            if self.node_repo.get_node(explicit) is not None:
                raise OperationError(f"'{explicit}' already exists", 409)
            if (owner := archived_owner(self._project_root(), explicit)) is not None:
                raise OperationError(
                    f"'{explicit}' is archived: run tm spec unarchive {owner} to bring it back", 409
                )
            return explicit
        counter = 1
        while (
            self.node_repo.get_node(f"{auto_prefix}{counter}") is not None
            or archived_owner(self._project_root(), f"{auto_prefix}{counter}") is not None
        ):
            counter += 1
        return f"{auto_prefix}{counter}"
