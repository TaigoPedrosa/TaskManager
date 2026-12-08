"""Cutting, continuing and putting back a step's worktrees, branches and base refs."""

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from subprocess import CalledProcessError
from typing import Any

from taskmanager.core.models import Node
from taskmanager.core.status import Action, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine import sparse
from taskmanager.engine.claims.core import ClaimsCore, _log, _nothing
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import GitManager, cone_of
from taskmanager.engine.operations import OperationError


def squash_lines(merge: str) -> dict[str, str]:
    return dict(re.findall(r"^squash: (\S+) ([0-9a-f]{7,64})$", merge, re.MULTILINE))


def _aside_of(worktree: Path) -> Path:
    n = 1
    while worktree.with_name(f"{worktree.name}@{n}").exists():
        n += 1
    return worktree.with_name(f"{worktree.name}@{n}")


class ClaimsWorktrees(ClaimsCore):
    def _step_branch(self, node: Node, action: Action) -> str:
        """The branch a step works on: the node's own, or for a review of landed code, the
        target it landed on in its first repository."""
        if action == Action.REVIEW and node.claimed_from == Status.LANDED:
            return self.target_ref(node.id, next(iter(self.repos_of(node.id)), None))
        return self.branch_of(node.id)

    @staticmethod
    def _past_landing(node: Node, action: Action) -> bool:
        """A container's review of its landed target, or the fix of what that review found: both
        work in every repository its code landed in, whether its own branch is there or not."""
        if action == Action.REVIEW:
            return node.claimed_from == Status.LANDED
        return action == Action.FIX and node.fix_for in (Outcome.REJECT, Outcome.APPROVE)

    def step_repos(self, node: Node, action: Action) -> list[str]:
        """The repositories a step works in: a container's own, narrowed before landing to those
        where its branch exists."""
        repos = self.repos_of(node.id)
        if self.is_container(node) and not self._past_landing(node, action):
            branch = self._step_branch(node, action)
            repos = [r for r in repos if gitops.rev_parse(self.root / r, f"refs/heads/{branch}")]
        return repos

    def step_worktrees(
        self, node: Node, action: Action, repos: list[str], worktree: str | None
    ) -> dict[str, str]:
        """The worktrees a claim's `worktree` names, as `_cut` laid them out: one per repository
        under it for a container, the path itself for a task."""
        if worktree is None or action not in (Action.IMPLEMENT, Action.FIX):
            return {}
        if self.is_container(node):
            return {repo: f"{worktree}/{repo}" for repo in repos}
        return {repos[0]: worktree} if repos else {}

    def sparse_dirs(self, node_id: str, repo: str) -> tuple[str, ...] | None:
        """The cone `repo`'s worktrees for `node_id` check out, `repos.<repo>.sparse` filled from
        the node and its parents, nearest first. None for a full checkout."""
        directories = self.config.repo(repo).sparse
        if directories is None:
            return None
        chain: list[tuple[str, Mapping[str, Any]]] = []
        current, seen = node_id, {node_id}
        while True:
            chain.append((current, self.node(current).frontmatter))
            parents = self.ops.node_repo.get_parent_ids(current)
            if not parents or parents[0] in seen:
                break
            current = parents[0]
            seen.add(current)
        try:
            return sparse.fill(directories, chain)
        except sparse.SparseValueError as exc:
            raise OperationError(str(exc), 409) from exc

    @staticmethod
    def cones_in(worktrees: Mapping[str, str]) -> dict[str, list[str]]:
        """The cone of each tree that is sparse; a full tree is absent."""
        cones = {repo: cone_of(Path(tree)) for repo, tree in worktrees.items()}
        return {repo: list(cone) for repo, cone in cones.items() if cone is not None}

    @classmethod
    def _sparse_map(
        cls,
        action: Action,
        worktrees: Mapping[str, str],
        cones: Mapping[str, tuple[str, ...] | None],
    ) -> dict[str, list[str]]:
        if action == Action.REVIEW:
            return {repo: list(cone) for repo, cone in cones.items() if cone is not None}
        if action in (Action.IMPLEMENT, Action.FIX):
            return cls.cones_in(worktrees)
        return {}

    def lease_sparse(
        self, node: Node, action: Action, repos: list[str], worktrees: Mapping[str, str]
    ) -> dict[str, list[str]]:
        """`ClaimResult.sparse` rebuilt for a lease read; a review whose fill is now refused
        leaves that repository out."""
        cones: dict[str, tuple[str, ...] | None] = {}
        if action == Action.REVIEW:
            for repo in repos:
                try:
                    cones[repo] = self.sparse_dirs(node.id, repo)
                except OperationError:
                    cones[repo] = None
        return self._sparse_map(action, worktrees, cones)

    def squashes_of(self, node: Node, action: Action, repos: list[str]) -> dict[str, str]:
        if action != Action.REVIEW or node.claimed_from != Status.LANDED:
            return {}
        recorded = self.recorded_squashes(node.id)
        return {repo: recorded[repo] for repo in repos if repo in recorded}

    def recorded_squashes(self, node_id: str) -> dict[str, str]:
        """The latest `squash: <repo> <sha>` line of the node's `:merge` section per repository:
        the commit its landing put on the target."""
        found = self.nodes.get_section(node_id, "merge")
        return squash_lines(found.content if found else "")

    def _cut(
        self,
        node: Node,
        repos: list[str],
        worktree_dir: Path | None,
        token: str,
        *,
        fix: bool,
        cones: Mapping[str, tuple[str, ...] | None],
    ) -> tuple[str, dict[str, str]]:
        """A worktree of the node's branch in each repository. A branch that already exists is
        checked out as it stands, never cut again: a fix continues its implement's commits, and a
        reopened or re-imported node resumes its branch. Write-time validation refuses a change
        of target once the branch exists, so an existing branch is cut from this node's target.
        A fix whose branch, in that repository, carries nothing its target lacks, as after a
        landing, builds on what landed: a task's branch is retired and the fix cut from the
        target, while a container's branch continues with the target merged in, so every tip it
        ever had stays in its history."""
        # An absolute worktree_dir replaces the root: `Path / absolute` is the absolute path.
        base_dir = self.root / (worktree_dir or self.config.worktree_dir)
        branch = self.branch_of(node.id)
        owner = CutOwner("lease", token)

        if not self.is_container(node):
            repo = repos[0]
            repo_dir, base = self.root / repo, self._base_ref(node.id, repo)
            at = base_dir / (node.id if repo == "." else f"{repo}-{node.id}")
            if fix and self._spent(repo_dir, branch, base):
                self._retire(repo, branch)
            self._note_aside(node.id, self._clear_cut_path(repo_dir, at, token))
            path = str(
                GitManager(repo_dir).create_worktree(
                    branch, at, base, owner=owner, sparse=cones[repo]
                )
            )
            return path, {repo: path}
        # Every base resolves before the first worktree, so a repository that refuses leaves none
        # behind in the repositories before it.
        bases = {repo: self._base_ref(node.id, repo) for repo in repos}
        # A container is never implemented: its only step with a worktree is a fix.
        squashes = self.recorded_squashes(node.id)
        worktrees: dict[str, str] = {}
        for repo in repos:
            repo_dir, at = self.root / repo, base_dir / node.id / repo
            if self._spent(repo_dir, branch, bases[repo], squashes.get(repo)):
                # Noted as each repository moves: a later repository's refusal must not leave a
                # moved branch or a set-aside worktree named nowhere.
                moved = self._continue(node.id, repo, branch, bases[repo])
                if moved:
                    self.note(node.id, "merge", "\n".join(moved))
            self._note_aside(node.id, self._clear_cut_path(repo_dir, at, token))
            worktrees[repo] = str(
                GitManager(repo_dir).create_worktree(
                    branch, at, bases[repo], owner=owner, sparse=cones[repo]
                )
            )
        return str(base_dir / node.id), worktrees

    def _continue(self, node_id: str, repo: str, branch: str, base: str) -> list[str]:
        """Moves `branch` in `repo` onto `base`'s head `H` while keeping its old tip in its
        history: a fast-forward when the tip is behind `H`, else a merge commit holding `H`'s
        tree on the old tip and `H`. The `:merge` lines of what moved, for the caller to write
        once its own write has committed; none when the branch is absent or holds `H`."""
        return self._continuation(node_id, repo, branch, base)[0]

    def _continuation(
        self, node_id: str, repo: str, branch: str, base: str
    ) -> tuple[list[str], Callable[[], None]]:
        """`_continue`'s lines, and a function that puts the branch and its worktree back where
        they were and raises nothing."""
        repo_dir = self.root / repo
        self._drop_dead_cuts(repo_dir, branch)
        old = gitops.rev_parse(repo_dir, f"refs/heads/{branch}")
        head = gitops.rev_parse(repo_dir, base)
        if not old or gitops.is_ancestor(repo_dir, head, old):
            return [], _nothing
        if gitops.is_ancestor(repo_dir, old, head):
            new, how = head, f"fast-forwarded to {head[:12]}"
        else:
            tree = gitops.tree_of(repo_dir, head)
            subject = f"merge({node_id}): continue {branch} on {base}"
            new = gitops.commit_merge(repo_dir, tree, old, head, subject)
            how = f"{base} merged in at {new[:12]}"
        lines = [f"{repo}: {branch} continues from {old[:12]}, {how}"]

        def refused(detail: str) -> OperationError:
            return OperationError(f"could not continue {branch} in {repo}: {detail}".strip(), 409)

        def move_back() -> None:
            moved = gitops.move_branch(repo_dir, branch, old, new)
            if moved.returncode != 0:
                _log.warning("could not restore %s in %s: %s", branch, repo, moved.stderr)

        worktree = GitManager(repo_dir).find_worktree(branch)
        if worktree is None:
            moved = gitops.move_branch(repo_dir, branch, new, old)
            if moved.returncode != 0:
                raise refused(moved.stderr)
            return lines, move_back
        if gitops.tracked_clean(worktree) and gitops.rev_parse(worktree, "HEAD") == old:
            moved = gitops.fast_forward(worktree, new)
            if moved.returncode != 0:
                raise refused(moved.stderr)

            def rewind() -> None:
                try:
                    gitops.rewind(worktree, old)
                except CalledProcessError as exc:
                    _log.warning("could not restore %s in %s: %s", branch, repo, exc.stderr)

            return lines, rewind
        aside = _aside_of(worktree)
        try:
            gitops.detach(worktree)
            gitops.move_worktree(repo_dir, worktree, aside)
        except CalledProcessError as exc:
            self._put_back(repo, branch, worktree, aside)
            raise refused(exc.stderr) from exc
        moved = gitops.move_branch(repo_dir, branch, new, old)
        if moved.returncode != 0:
            self._put_back(repo, branch, worktree, aside)
            raise refused(moved.stderr)

        def put_back() -> None:
            move_back()
            self._put_back(repo, branch, worktree, aside)

        kept = f"{repo}: {branch} worktree with uncommitted changes kept at {aside}"
        return [*lines, kept], put_back

    def set_aside(self, node_id: str, repo: str, branch: str) -> None:
        """Detaches a worktree of `branch` that holds uncommitted changes and moves it to
        `<path>@<n>`, so the branch moves under no checkout of a dead run's edits: they stay
        where the `:merge` line says, and the next claim cuts a fresh worktree. A clean checkout
        stays, and moves with the branch."""
        repo_dir = self.root / repo
        self._drop_dead_cuts(repo_dir, branch)
        worktree = GitManager(repo_dir).find_worktree(branch)
        changed = gitops.uncommitted_paths(worktree) if worktree is not None else []
        if worktree is None or not changed:
            return
        aside = _aside_of(worktree)
        try:
            gitops.detach(worktree)
            gitops.move_worktree(repo_dir, worktree, aside)
        except CalledProcessError as exc:
            self._put_back(repo, branch, worktree, aside)
            raise OperationError(
                f"could not set aside {worktree} in {repo}: {exc.stderr or exc}".strip(), 409
            ) from exc
        self.note(
            node_id,
            "merge",
            f"{repo}: {branch} worktree with uncommitted changes set aside at {aside}: "
            + ", ".join(changed),
        )

    def set_aside_changes(self, worktrees: Mapping[str, str]) -> dict[str, list[str]]:
        """Repository name to the absolute path of each uncommitted file in every detached
        worktree set aside from a path a claim hands over: a dead run's edits the fresh tree
        does not hold. A repository with none is absent."""
        found: dict[str, list[str]] = {}
        for repo, path in worktrees.items():
            tree = Path(path).resolve()
            name = re.compile(rf"{re.escape(tree.name)}@\d+")
            for entry in gitops.worktree_entries(self.root / repo):
                if (
                    entry.branch is None
                    and entry.path.parent == tree.parent
                    and name.fullmatch(entry.path.name)
                ):
                    changed = gitops.uncommitted_paths(entry.path)
                    found.setdefault(repo, []).extend(str(entry.path / p) for p in changed)
        return {repo: paths for repo, paths in found.items() if paths}

    def _put_back(self, repo: str, branch: str, worktree: Path, aside: Path) -> None:
        """Returns a worktree `_continue` set aside to its path and its branch, raising nothing."""
        try:
            if aside.exists():
                gitops.move_worktree(self.root / repo, aside, worktree)
            gitops.attach(worktree, branch)
        except CalledProcessError as exc:
            _log.warning("could not restore %s's worktree in %s: %s", branch, repo, exc.stderr)

    def _note_aside(self, node_id: str, lines: list[str]) -> None:
        if lines:
            self.note(node_id, "merge", "\n".join(lines))

    def _clear_cut_path(self, repo_dir: Path, path: Path, token: str) -> list[str]:
        """Readies `path` for a cut. A tree registered there by a cut whose owner is gone, a kill
        mid-checkout included, is dropped; one locked by a live owner or by hand refuses the
        claim. A folder git does not list is set aside, never deleted: the `:merge` line names
        where it went. Its name keeps clear of the `<worktree>@<n>` a retired branch's worktree
        takes."""
        gitops.prune_worktrees(repo_dir)
        own = CutOwner("lease", token)
        entry = next(
            (e for e in gitops.worktree_entries(repo_dir) if e.path == path.resolve()), None
        )
        if entry is not None:
            if entry.locked is not None:
                gitops.drop_worktree(
                    repo_dir, path, keep_work=False, alive=self.ops.cut_alive, own=own
                )
                if any(e.path == path.resolve() for e in gitops.worktree_entries(repo_dir)):
                    raise OperationError(f"{path} is locked: {entry.locked}", 409)
            return []
        if not path.exists():
            return []
        n = 1
        while path.with_name(f"{path.name}@unregistered-{n}").exists():
            n += 1
        aside = path.with_name(f"{path.name}@unregistered-{n}")
        os.rename(path, aside)
        repo = os.path.relpath(repo_dir, self.root)
        return [f"{repo}: {path} held no git registration; set aside at {aside}"]

    def _drop_dead_cuts(self, repo_dir: Path, branch: str) -> None:
        """Drops every tree of `branch` locked by a tm cut whose owner is gone, so moving or
        retiring the branch's worktree never meets a half-checked-out tree."""
        for entry in gitops.worktree_entries(repo_dir):
            if entry.branch == branch and entry.locked is not None:
                gitops.drop_worktree(
                    repo_dir, entry.path, keep_work=False, alive=self.ops.cut_alive
                )

    @staticmethod
    def _spent(repo_dir: Path, branch: str, base: str, squash: str | None = None) -> bool:
        """A branch (False when absent) whose merge into `base` changes nothing, read from this repository's
        git and not from the node's record: a squashed container's branch is no ancestor of its
        target, yet merging it changes nothing, while a branch holding a commit `base` lacks (a
        fix the landing never reached in this repository) is kept, and so is one that conflicts.
        A target that edited a line again after `squash` took the branch makes that merge
        conflict, so a branch that does not carry its squash is read against the squash too."""
        if gitops.holds_nothing_past(repo_dir, base, branch):
            return True
        return (
            squash is not None
            and gitops.is_ancestor(repo_dir, squash, base)
            and not gitops.is_ancestor(repo_dir, squash, branch)
            and gitops.holds_nothing_past(repo_dir, squash, branch)
        )

    def _base_ref(self, node_id: str, repo: str) -> str:
        """The ref `node_id`'s branch is cut from in `repo`, creating each ancestor container
        branch on the way: a node builds on its landing target, never on the top branch past a
        parent that has not landed. A top branch not on its remote yet is cut from the repository's
        default branch, and the first landing on it creates it; with that one missing too, the
        claim is refused, since the landing would have nowhere to push."""
        repo_dir = self.root / repo
        parent = self.ops.landing_parent(self.node(node_id).id)
        if parent is None:
            top, remote = self.fetched_top(node_id, repo, fresh=True), self.ops.remote(repo)
            ref = gitops.tracking(remote, top)
            if not gitops.rev_parse(repo_dir, ref):
                lands = f"by pushing to {remote}" if remote else f"on {top}"
                raise OperationError(
                    f"{repo} has no {ref}: tm cuts branches from {ref} and lands {lands}", 409
                )
            return ref
        parent_branch = self.branch_of(parent)
        if not gitops.rev_parse(repo_dir, f"refs/heads/{parent_branch}"):
            gitops.ensure_branch(repo_dir, parent_branch, self._base_ref(parent, repo))
        return parent_branch

    def base_of(self, node_id: str, repo: str) -> str:
        """The branch `node_id`'s branch is read against in `repo`: the container branch it
        lands on, else its top as `fetched_top` reads it, which is the default branch the
        branch was cut from until the first landing creates the top."""
        parent = self.ops.landing_parent(node_id)
        return self.branch_of(parent) if parent else self.fetched_top(node_id, repo)

    def fetched_top(self, node_id: str, repo: str, *, fresh: bool = False) -> str:
        """The branch `node_id`'s chain lands on at the top in `repo`, fetched. One that does not
        exist yet reads as the repository's default branch, which the first landing on it
        creates."""
        repo_dir, remote = self.root / repo, self.ops.remote(repo)
        top, default = self.ops.landing_branch(node_id, repo), self.ops.default_branch(repo)
        self.seed_top(repo, top)
        self._fetch(repo, remote, top, fresh)
        if top != default and not gitops.rev_parse(repo_dir, gitops.tracking(remote, top)):
            self._fetch(repo, remote, default, fresh)
            return default
        return top

    def seed_top(self, repo: str, top: str) -> None:
        """With landings kept local, a top that is not a local branch yet is cut from what the
        fetch remote holds: the branch itself, else its default branch. An existing local top is
        the owner's to manage and is never touched."""
        remote = self.config.fetch_remote(repo)
        repo_dir = self.root / repo
        if self.ops.remote(repo) is not None or remote is None:
            return
        if gitops.rev_parse(repo_dir, f"refs/heads/{top}"):
            return
        # A failed fetch is not an error: the claim then refuses a repository with no base.
        gitops.fetch(repo_dir, remote, top)
        source = gitops.tracking(remote, top)
        if not gitops.rev_parse(repo_dir, source):
            default = self.ops.default_branch(repo)
            gitops.fetch(repo_dir, remote, default)
            source = gitops.tracking(remote, default)
        if gitops.rev_parse(repo_dir, source):
            gitops.ensure_branch(repo_dir, top, source)

    def _fetch(self, repo: str, remote: str | None, branch: str, fresh: bool) -> None:
        """A failed fetch leaves the tracking ref an earlier fetch wrote, which `fresh` refuses to
        read as current. A branch the remote answers that it lacks fails the fetch too: its
        tracking ref, if one is left, names a branch that is gone and is dropped."""
        if gitops.fetch(self.root / repo, remote, branch) or not fresh or remote is None:
            return
        repo_dir, ref = self.root / repo, gitops.tracking(remote, branch)
        if not gitops.rev_parse(repo_dir, ref):
            return
        sha, listed = gitops.ls_remote(repo_dir, remote, f"refs/heads/{branch}")
        if listed.returncode == 0 and not sha:
            gitops.drop_tracking(repo_dir, remote, branch)
            return
        raise OperationError(
            f"could not fetch {branch} from {remote} in {repo}: {ref} may be behind it", 409
        )

    def _retire(self, repo: str, branch: str) -> tuple[str, Callable[[], None]]:
        """Retires `branch` in `repo`: the name it moved to, and a function that moves it back and
        raises nothing."""
        repo_dir = self.root / repo
        if not gitops.rev_parse(repo_dir, f"refs/heads/{branch}"):
            return "", _nothing
        self._drop_dead_cuts(repo_dir, branch)
        n = 1
        while gitops.rev_parse(repo_dir, f"refs/heads/{branch}@{n}"):
            n += 1
        worktree = GitManager(repo_dir).find_worktree(branch)
        retired = worktree.with_name(f"{worktree.name}@{n}") if worktree is not None else None

        def undo() -> None:
            try:
                if gitops.rev_parse(repo_dir, f"refs/heads/{branch}@{n}"):
                    gitops.rename_branch(repo_dir, f"{branch}@{n}", branch)
                if worktree is not None and retired is not None and retired.exists():
                    gitops.move_worktree(repo_dir, retired, worktree)
            except CalledProcessError as exc:
                _log.warning("could not restore %s in %s: %s", branch, repo, exc.stderr or exc)

        try:
            if worktree is not None and retired is not None:
                gitops.move_worktree(repo_dir, worktree, retired)
            gitops.rename_branch(repo_dir, branch, f"{branch}@{n}")
        except CalledProcessError as exc:
            undo()
            raise OperationError(
                f"could not retire {branch} in {repo}: {exc.stderr or exc}".strip(), 409
            ) from exc
        return f"{branch}@{n}", undo
