import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from taskmanager.engine.cuts import CutOwner, cut_reason, parse_cut_reason
from taskmanager.engine.reap import spawn_reaper, trash_path

ZERO_OID = "0" * 40


class GitManager:
    def __init__(self, repo_root: Path) -> None:
        self.root = Path(repo_root).resolve()
        self.repo_root = self.root

    def get_common_dir(self) -> Path:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        )
        common_path = Path(res.stdout.strip())
        if not common_path.is_absolute():
            return (self.root / common_path).resolve()
        return common_path.resolve()

    def create_worktree(
        self,
        branch_name: str,
        worktree_path: Path,
        base_ref: str = "HEAD",
        *,
        owner: CutOwner,
        sparse: tuple[str, ...] | None,
    ) -> Path:
        """`--no-track`: a branch cut from `<remote>/<target>` would otherwise push to `<target>`.

        Returns the worktree actually in use, which is `worktree_path` on a fresh checkout but
        the branch's existing worktree when one is already checked out elsewhere: `git worktree
        add` on a branch checked out elsewhere exits 128, and a later stage reclaiming the same
        `tm/<id>` branch at a different `--worktree-dir` is handed its worktree back as it was,
        with the cone it has: an agent may have widened it.
        """
        target = Path(worktree_path)
        if target.exists():
            head = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=target,
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
            if head != branch_name:
                raise ValueError(f"{target} exists and is not the worktree of {branch_name}")
            return target

        existing = self.find_worktree(branch_name)
        if existing is not None:
            return existing

        target.parent.mkdir(parents=True, exist_ok=True)
        branch_exists = (
            subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"],
                cwd=self.root,
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        # A fix round reuses the branch its first round cut.
        cut_worktree(
            self.root,
            target,
            owner=owner,
            branch=branch_name,
            base=base_ref,
            new_branch=not branch_exists,
            detach=False,
            sparse=sparse,
        )
        return target

    def find_worktree(self, branch_name: str) -> Path | None:
        """The worktree that has `branch_name` checked out, in this repository, if any."""
        for entry in worktree_entries(self.root):
            if entry.branch == branch_name:
                return entry.path
        return None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def rev_parse(repo: Path, ref: str) -> str:
    """The commit `ref` names in `repo`, or "" when it names none (or `repo` is no repository)."""
    res = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return res.stdout.strip() if res.returncode == 0 else ""


def tree_of(repo: Path, ref: str) -> str:
    """The tree `ref` holds, or "" when it names no commit."""
    res = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}")
    return res.stdout.strip() if res.returncode == 0 else ""


def commit_tree(repo: Path, tree: str, parent: str, subject: str) -> str:
    """A commit holding `tree` on top of `parent` alone, with `subject` and no body."""
    return _run(repo, "commit-tree", tree, "-p", parent, "-m", subject)


def commit_merge(repo: Path, tree: str, first: str, second: str, subject: str) -> str:
    """A merge commit holding `tree` on `first` and `second`, written without a worktree."""
    return _run(repo, "commit-tree", tree, "-p", first, "-p", second, "-m", subject)


def move_branch(repo: Path, branch: str, new: str, old: str) -> subprocess.CompletedProcess[str]:
    """Moves `branch` to `new` only while it still points at `old`: a compare-and-swap."""
    return _git(repo, "update-ref", f"refs/heads/{branch}", new, old)


def fast_forward(worktree: Path, sha: str) -> subprocess.CompletedProcess[str]:
    return _git(worktree, "merge", "--ff-only", "-q", sha)


def rewind(worktree: Path, sha: str) -> None:
    """Moves `worktree`'s branch and files back to `sha`, refusing where a local change would be
    lost."""
    _run(worktree, "reset", "-q", "--keep", sha)


def detach(worktree: Path) -> None:
    """Detaches `worktree` at its HEAD, keeping whatever it holds uncommitted."""
    _run(worktree, "checkout", "-q", "--detach")


def attach(worktree: Path, branch: str) -> None:
    """Points a detached `worktree`'s HEAD back at `branch` without touching its files."""
    _run(worktree, "symbolic-ref", "HEAD", f"refs/heads/{branch}")


def tracked_changes(worktree: Path) -> list[str]:
    """The tracked paths in `worktree` that differ from its HEAD; untracked files do not count."""
    out = _git(worktree, "status", "--porcelain", "--untracked-files=no").stdout
    return [line[3:] for line in out.splitlines()]


def tracked_clean(worktree: Path) -> bool:
    return not tracked_changes(worktree)


def reset_soft(worktree: Path, sha: str) -> None:
    _run(worktree, "reset", "--soft", sha)


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", a, b).returncode == 0


def has_commit_titled(repo: Path, ref: str, *prefixes: str) -> bool:
    """True when a commit reachable from `ref` has a subject starting with one of `prefixes`; a
    git error reads as none."""
    greps = [f"--grep={p}" for p in prefixes]
    res = _git(repo, "log", "-1", "--format=%H", "--fixed-strings", *greps, ref)
    return res.returncode == 0 and bool(res.stdout.strip())


def diff_quiet(repo: Path, base: str, branch: str) -> bool:
    """True when `branch` changes no file against its merge base with `base`.

    Trees, not commits: a sync merge commit that brought nothing of the branch's own is not a
    change. A git error reads as a change, so nothing completes on a failed comparison.
    """
    return _git(repo, "diff", "--quiet", f"{base}...{branch}").returncode == 0


def changed_files(repo: Path, base: str, branch: str) -> list[str]:
    """Every file `branch` changes against its merge base with `base`; none on a git error."""
    # NUL-separated: git C-quotes a non-ASCII name otherwise, and the quoted form matches no glob.
    res = _git(repo, "diff", "--name-only", "-z", f"{base}...{branch}")
    return res.stdout.split("\0")[:-1] if res.returncode == 0 else []


def unified_diff(repo: Path, base: str, branch: str) -> str:
    """`branch`'s changes against its merge base with `base`, with no context lines; empty on a
    git error, as `changed_files` reads one."""
    return _git(
        repo,
        "-c",
        "core.quotePath=false",
        "diff",
        "-U0",
        "--no-color",
        "--no-ext-diff",
        f"{base}...{branch}",
    ).stdout


def merge_base(repo: Path, a: str, b: str) -> str:
    """The commit `a...b` diffs from, or "" when the two share none or either names no commit."""
    res = _git(repo, "merge-base", a, b)
    return res.stdout.strip() if res.returncode == 0 else ""


def show(repo: Path, ref: str, path: str) -> str:
    """`path`'s content at `ref`, or "" when `ref` holds no such file (a submodule's path)."""
    return _git(repo, "show", f"{ref}:{path}").stdout


def tracking(remote: str | None, branch: str) -> str:
    """Where `branch` is read: its remote-tracking ref, or with no remote the local branch."""
    return f"{remote}/{branch}" if remote else branch


def drop_tracking(repo: Path, remote: str, branch: str) -> None:
    _git(repo, "update-ref", "-d", f"refs/remotes/{remote}/{branch}")


def missing_remote(repo_dir: Path, repo: str | None, remote: str | None) -> str | None:
    """Why `repos.<repo>.remote` cannot be used in `repo_dir`, or None when it can."""
    if remote is None or _git(repo_dir, "remote", "get-url", remote).returncode == 0:
        return None
    return (
        f"repos.{repo or '.'}.remote names '{remote}', which {repo_dir} has no remote of: set it "
        f"to one `git -C {repo_dir} remote -v` lists, or to null for a repository with no remote"
    )


def fetch(repo: Path, remote: str | None, branch: str) -> bool:
    """With no remote the local branch is the one read, so there is nothing to fetch."""
    return remote is None or _git(repo, "fetch", "-q", remote, branch).returncode == 0


@cache
def valid_branch(name: str) -> bool:
    """`git check-ref-format --branch` accepts `name` as written: inside a repository it would
    also expand `@{-1}`, which names no branch of its own."""
    res = subprocess.run(
        ["git", "check-ref-format", "--branch", name], capture_output=True, text=True, check=False
    )
    return res.returncode == 0 and res.stdout.strip() == name


def ensure_branch(repo: Path, branch: str, base: str) -> bool:
    """Creates `branch` at `base` unless it exists; True when it was created.

    One `update-ref` with an empty old value, so of two claims creating the same branch at once
    exactly one creates it and the other reads False. A bare ref carries no upstream, so a bare
    `git push` from a branch cut from `<remote>/<target>` never targets the deploying `<target>`.
    """
    ref = f"refs/heads/{branch}"
    sha = _run(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    res = _git(repo, "update-ref", ref, sha, "")
    if res.returncode == 0:
        return True
    if rev_parse(repo, ref):
        return False
    raise subprocess.CalledProcessError(res.returncode, res.args, res.stdout, res.stderr)


def rename_branch(repo: Path, old: str, new: str) -> None:
    _run(repo, "branch", "-m", old, new)


def move_worktree(repo: Path, old: Path, new: Path) -> None:
    _run(repo, "worktree", "move", str(old), str(new))


def merge_no_ff(worktree: Path, ref: str, subject: str, base: str | None = None) -> bool:
    """False on a conflict, leaving the merge in progress for an agent to resolve; any other
    refusal (a hook, a lock, unrelated histories) raises, since there is no merge to resolve.

    With `base`, the three-way merge uses that commit as the common ancestor instead of the
    merge base the history gives, which a squash landing leaves far behind. That path writes the
    commit with plumbing, so pre-merge-commit and commit-msg hooks do not run and never refuse."""
    if base is not None:
        return _merge_on(worktree, ref, subject, base)
    res = _git(worktree, "merge", "--no-ff", "--no-edit", "-m", subject, ref)
    if res.returncode == 0:
        return True
    if rev_parse(worktree, "MERGE_HEAD"):
        return False
    raise subprocess.CalledProcessError(res.returncode, res.args, res.stdout, res.stderr)


def _merge_on(worktree: Path, ref: str, subject: str, base: str) -> bool:
    res = _git(worktree, "merge-tree", "--write-tree", "--merge-base", base, "HEAD", ref)
    if res.returncode == 0:
        sha = _run(
            worktree, "commit-tree", res.stdout.split("\n", 1)[0], "-p", "HEAD", "-p", ref,
            "-m", subject,
        )  # fmt: skip
        _run(worktree, "reset", "--hard", "-q", sha)
        return True
    if res.returncode != 1:
        raise subprocess.CalledProcessError(res.returncode, res.args, res.stdout, res.stderr)
    # merge-tree only writes a tree; the conflict an agent resolves needs the index, the markers
    # and MERGE_HEAD, which a merge in progress is made of.
    _run(worktree, "read-tree", "-m", "-u", base, "HEAD", ref)
    _git(worktree, "merge-index", "git-merge-one-file", "-a")
    head = rev_parse(worktree, ref)
    for name, text in (("MERGE_HEAD", head), ("MERGE_MSG", subject)):
        path = Path(_run(worktree, "rev-parse", "--git-path", name))
        (path if path.is_absolute() else worktree / path).write_text(text + "\n")
    return False


def holds_nothing_past(repo: Path, squash: str, branch: str) -> bool:
    """True when merging `branch` into `squash` changes nothing: every change the branch
    carries is already in the commit that squashed it."""
    res = _git(repo, "merge-tree", "--write-tree", squash, branch)
    return res.returncode == 0 and res.stdout.split("\n", 1)[0] == tree_of(repo, squash)


def delete_branch(repo: Path, branch: str, at: str) -> bool:
    """Deletes `branch` only if it still points at `at`."""
    return _git(repo, "update-ref", "-d", f"refs/heads/{branch}", at).returncode == 0


def ls_remote(
    repo: Path, remote: str | None, ref: str
) -> tuple[str, subprocess.CompletedProcess[str]]:
    """The sha `remote` (with none, `repo` itself) holds for `ref` ("" when it cannot be read),
    and the run that read it."""
    res = _git(repo, "ls-remote", remote or ".", ref)
    fields = res.stdout.split()
    return (fields[0] if res.returncode == 0 and fields else ""), res


def rev_list(repo: Path, span: str, *options: str) -> list[str]:
    """The commits `span` (`a..b`) names under `options`, newest first; empty on a git error."""
    res = _git(repo, "rev-list", *options, span)
    return res.stdout.split() if res.returncode == 0 else []


def fork_point(repo: Path, tip: str, base: str) -> str:
    """The newest commit on `tip`'s first-parent chain that is also on `base`'s, "" when they
    share none. A landing merges the branch in as the second parent and a continue merge keeps the
    branch first, so this stays the commit the branch was first cut from."""
    on_base = set(_git(repo, "rev-list", "--first-parent", base).stdout.split())
    chain = _git(repo, "rev-list", "--first-parent", tip).stdout.split()
    return next((sha for sha in chain if sha in on_base), "")


def contains(repo: Path, sha: str) -> list[str]:
    """The local branches whose history holds `sha`; empty on a git error."""
    res = _git(repo, "for-each-ref", "--format=%(refname:short)", "--contains", sha, "refs/heads")
    return res.stdout.split() if res.returncode == 0 else []


def push(
    worktree: Path, remote: str | None, target: str, force_with_lease: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Never forced but for `force_with_lease` (`<ref>:<expected sha>`), which only the
    repository's own push uses: a push refused because the target moved is merged in by the caller.

    With no remote the repository receives its own push: `updateInstead` moves a target checked
    out in a clean worktree along with its files, and refuses one with uncommitted changes. It
    publishes nothing, so the repository's `pre-push` hook does not run.
    """
    if remote is not None:
        return _git(worktree, "push", "-q", remote, f"HEAD:refs/heads/{target}")
    lease = [f"--force-with-lease={force_with_lease}"] if force_with_lease else []
    return _git(
        worktree,
        "push",
        "-q",
        "--no-verify",
        *lease,
        "--receive-pack=git -c receive.denyCurrentBranch=updateInstead receive-pack",
        ".",
        f"HEAD:refs/heads/{target}",
    )


def restore_if_half_applied(checkout: Path, pushed_tree: str) -> str:
    """Resets `checkout` to its HEAD when its index holds exactly `pushed_tree`, the state a
    push that lost the ref leaves behind. "clean" when the index already is HEAD's, "restored"
    after the reset, "left" for any other change, which is not ours to discard."""
    index = _git(checkout, "write-tree").stdout.strip()
    if index == tree_of(checkout, "HEAD"):
        return "clean"
    if index != pushed_tree:
        return "left"
    _git(checkout, "reset", "--hard", "-q", "HEAD")
    return "restored"


def holds_only_its_index(worktree: Path) -> bool:
    """Nothing in `worktree` differs from its HEAD but the `.codegraph/` index a claim seeds,
    which git counts as untracked unless the repository ignores it."""
    res = _git(worktree, "status", "--porcelain", "--untracked-files=all")
    lines = res.stdout.splitlines()
    return res.returncode == 0 and all(line.startswith("?? .codegraph/") for line in lines)


def ignore_locally(worktree: Path, pattern: str) -> None:
    """Adds `pattern` to the repository's `info/exclude`, which every worktree of it reads, unless
    a line of it already is `pattern`. A directory git does not manage is left alone."""
    res = _git(worktree, "rev-parse", "--git-path", "info/exclude")
    if res.returncode != 0:
        return
    exclude = worktree / res.stdout.strip()
    held = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    if pattern in held.splitlines():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    gap = "" if not held or held.endswith("\n") else "\n"
    exclude.write_text(f"{held}{gap}{pattern}\n", encoding="utf-8")


def uncommitted_paths(worktree: Path) -> list[str]:
    """Every path in `worktree` that differs from its HEAD or is untracked and not ignored, each
    untracked file named on its own; empty when `worktree` is no git tree."""
    res = _git(worktree, "status", "--porcelain", "-z", "--untracked-files=all")
    if res.returncode != 0:
        return []
    entries = iter(res.stdout.split("\0"))
    paths: list[str] = []
    for entry in entries:
        if not entry:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC":
            # A rename or a copy is followed by the path it came from.
            next(entries, None)
    return paths


def prune_worktrees(repo: Path) -> None:
    _git(repo, "worktree", "prune")


def cut_worktree(
    repo: Path,
    path: Path,
    *,
    owner: CutOwner,
    branch: str | None,
    base: str,
    new_branch: bool,
    detach: bool,
    sparse: tuple[str, ...] | None,
) -> Path:
    """Adds the tree locked by `owner` and unlocks it once checked out, so a kill mid-checkout
    leaves a registered tree whose lock names who made it. A failed checkout drops the tree.
    With `sparse`, the checkout holds the root files and those cone directories alone."""
    path.parent.mkdir(parents=True, exist_ok=True)
    reason = cut_reason(owner)
    add = ["worktree", "add", "--no-checkout", "--lock", "--reason", reason]
    if new_branch:
        add += ["--no-track", "-b", str(branch), str(path), base]
    elif detach:
        add += [str(path), "--detach", base]
    else:
        add += [str(path), str(branch)]
    _run(repo, *add)
    try:
        if sparse is not None:
            # With no index yet, `sparse-checkout set` cannot tell a file from a directory.
            for directory in sparse:
                if _git(path, "cat-file", "-t", f"HEAD:{directory}").stdout.strip() == "blob":
                    raise subprocess.CalledProcessError(
                        1,
                        ["git", "sparse-checkout", "set"],
                        stderr=f"'{directory}' is not a directory",
                    )
            _run(path, "sparse-checkout", "set", "--cone", "--", *sparse)
        _run(path, "reset", "--hard", "-q")
        # `git worktree add --no-checkout` skips the hook a plain add runs after its checkout.
        head = _run(path, "rev-parse", "HEAD")
        _run(path, "hook", "run", "--ignore-missing", "post-checkout", "--", ZERO_OID, head, "1")
        locked = next((e.locked for e in worktree_entries(repo) if e.path == path.resolve()), None)
        if locked == reason:
            _run(repo, "worktree", "unlock", str(path))
        elif locked is not None:
            raise subprocess.CalledProcessError(
                1, ["git", "worktree", "unlock", str(path)], stderr=f"locked by {locked!r}"
            )
    except subprocess.CalledProcessError:
        drop_worktree(repo, path, keep_work=False, alive=lambda _: True, own=owner)
        raise
    return path


def cone_of(worktree: Path) -> tuple[str, ...] | None:
    """The cone directories `worktree` checks out, None for a full checkout or a missing path."""
    if not worktree.exists():
        return None
    enabled = _git(worktree, "config", "--get", "core.sparseCheckout")
    if enabled.stdout.strip() != "true":
        return None
    return tuple(_run(worktree, "sparse-checkout", "list").splitlines())


def settled(worktree: Path, ref: str) -> bool:
    """A handed-over merge is resolved: none in progress, no tracked change uncommitted, `ref` merged."""
    return (
        not rev_parse(worktree, "MERGE_HEAD")
        and _git(worktree, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
        and is_ancestor(worktree, ref, "HEAD")
    )


@dataclass(frozen=True)
class WorktreeEntry:
    path: Path
    branch: str | None
    # The lock's reason, `""` for a bare lock, None for an unlocked tree.
    locked: str | None


def worktree_entries(repo: Path) -> list[WorktreeEntry]:
    """Every worktree git registers for `repo`, from `git worktree list --porcelain`. A folder's
    own `.git` file is no substitute: git reuses admin ids once one is pruned."""
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    entries: list[WorktreeEntry] = []
    for block in out.split("\n\n"):
        path: Path | None = None
        branch: str | None = None
        locked: str | None = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree ") :]).resolve()
            elif line.startswith("branch refs/heads/"):
                branch = line[len("branch refs/heads/") :]
            elif line == "locked" or line.startswith("locked "):
                locked = line[len("locked ") :]
        if path is not None:
            entries.append(WorktreeEntry(path, branch, locked))
    return entries


def drop_worktree(
    repo: Path,
    path: Path,
    *,
    keep_work: bool,
    alive: Callable[[CutOwner], bool],
    own: CutOwner | None = None,
    rmdir_parent: bool = False,
) -> str:
    """ "dropped", "absent" or "kept: <reason>". The folder is renamed aside before git forgets
    it, so a stop at any step leaves the tree at its path and registered, or no folder at the
    path and a registration the next prune drops; a detached reaper deletes the renamed folder."""
    path = path.resolve()
    entry = next((e for e in worktree_entries(repo) if e.path == path), None)
    if entry is not None and entry.locked is not None:
        owner = parse_cut_reason(entry.locked)
        if owner is None:
            return f"kept: locked ({entry.locked or 'no reason'})"
        if owner != own and alive(owner):
            return f"kept: locked by a live cut ({entry.locked})"
    if keep_work and path.exists():
        if entry is None:
            return "kept: git does not list it"
        if entry.locked is None and not holds_only_its_index(path):
            return "kept: it holds uncommitted work"
    existed = path.exists()
    if existed:
        os.rename(path, trash_path(path))
    if entry is not None and entry.locked is not None:
        _run(repo, "worktree", "unlock", str(path))
    _run(repo, "worktree", "prune")
    spawn_reaper(path.parent, rmdir_parent)
    return "dropped" if existed or entry is not None else "absent"
