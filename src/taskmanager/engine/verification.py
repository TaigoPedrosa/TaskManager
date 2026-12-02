import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.engine import git as gitops
from taskmanager.engine.config import DEFAULT_BRANCH, VERIFY_TIMEOUT, ConfigStore
from taskmanager.engine.doctor import CODEGRAPH_INSTALL, codegraph_index


@dataclass
class VerificationResult:
    verification_id: int | None
    target_path: str
    verification_type: VerificationType
    passed: bool
    message: str
    # Ran out of time, which says nothing about the code under test.
    timed_out: bool = False


# Types that parsed Python only. No write accepts them; a stored one, read from an older estate
# or export, fails naming the language-neutral check.
RETIRED_VERIFICATIONS = frozenset({VerificationType.SYMBOL_SIGNATURE, VerificationType.AST_EXPORT})


def retired_verification(verification_type: VerificationType) -> str:
    return (
        f"{verification_type} is retired, it parsed Python only; check the file with a "
        "test_command: git -C <repo> grep -qE '<regex>' \"${TM_VERIFY_REF:-origin/main}\" -- <path>"
    )


_PATH_VERIFICATION_TYPES = frozenset({VerificationType.FILE_EXISTS, VerificationType.FILE_ABSENT})


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _relative_to_repo(target_path: str, target_repo: str) -> str:
    prefix = f"{target_repo}/"
    return target_path.removeprefix(prefix)


def _unborn(repo_root: Path, remote: str | None, branch: str, default: str) -> bool:
    """Whether `branch` is a landing target nothing has created yet: not the default branch, and
    not resolvable as `<remote>/<branch>` (or locally with no remote)."""
    return branch != default and not gitops.rev_parse(repo_root, gitops.tracking(remote, branch))


def _resolve_ref(
    repo_root: Path,
    target_repo: str,
    remote: str | None,
    ref: str | None,
    branch: str,
    default: str,
) -> tuple[str, str | None]:
    """The ref to read, and a fetch-failure message when the default ref could not be refreshed.

    A caller-supplied `ref` is read as-is, with no fetch. Otherwise the default is
    `<remote>/<branch>` after fetching it, or the local branch in a repository with no remote; a
    failed fetch is reported and never falls back to the working tree. A `branch` that does not
    exist yet reads as the repository's `default` branch, which the first landing on it creates.
    """
    if ref is not None:
        return ref, None
    if remote is None:
        unborn = _unborn(repo_root, remote, branch, default)
        return gitops.tracking(remote, default if unborn else branch), None
    fetched = _git(repo_root, "fetch", "-q", remote, branch)
    if fetched.returncode == 0:
        return gitops.tracking(remote, branch), None
    if _unborn(repo_root, remote, branch, default):
        branch, fetched = default, _git(repo_root, "fetch", "-q", remote, default)
        if fetched.returncode == 0:
            return gitops.tracking(remote, branch), None
    return gitops.tracking(remote, branch), (
        gitops.missing_remote(repo_root, target_repo, remote)
        or fetched.stderr.strip()
        or f"exit code {fetched.returncode}"
    )


def codegraph_regex(pattern: str | None) -> re.Pattern[str]:
    """A codegraph_query's `expected_pattern`, compiled; a ValueError says why it cannot judge."""
    if not pattern:
        raise ValueError(
            "has no expected_pattern, the regex its `codegraph query --json` output must match"
        )
    try:
        return re.compile(pattern)
    except re.error as e:
        raise ValueError(f"has an expected_pattern that is not a regex: {e}") from None


def codegraph_flags(query_json: str | None) -> list[str]:
    """A codegraph_query's `codegraph_query_json` as command-line flags; a ValueError says why
    it is not a JSON object of them."""
    try:
        flags = json.loads(query_json or "{}")
        return [arg for key, value in flags.items() for arg in (f"--{key}", str(value))]
    except ValueError, AttributeError:
        raise ValueError(
            f"has codegraph_query_json {query_json!r}, which is not a JSON object of query flags"
        ) from None


def run_in_group(argv: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """`argv` run in its own process group; on timeout the whole group is killed and reaped
    before `TimeoutExpired` is raised, so no grandchild outlives the call holding a pipe."""
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _index_tree(repo_root: Path, sha: str, tree: Path, timeout: float | None = None) -> str | None:
    """Export `sha` into `tree` and index it there, since codegraph reads a directory and never a
    git ref. The failure, or None once `tree` holds the index."""
    build = Path(tempfile.mkdtemp(prefix=f".{sha}-", dir=tree.parent))
    try:
        archive = subprocess.run(
            ["git", "-C", str(repo_root), "archive", "--format=tar", sha],
            capture_output=True,
            check=True,
        )
        listed = subprocess.run(
            ["git", "-C", str(repo_root), "ls-tree", "--name-only", sha],
            capture_output=True,
            check=True,
        )
        # An empty tree archives to a header and no member, which tarfile refuses to open.
        if listed.stdout:
            try:
                # ponytail: the whole archive sits in memory; stream it through a pipe when a
                # tree outgrows RAM.
                with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                    tar.extractall(build, filter="data")
            except tarfile.ReadError as exc:
                return f"`git archive` of {sha} is not a tar tarfile can read: {exc}"
        try:
            init = run_in_group(["codegraph", "init", "-y", str(build)], timeout)
        except subprocess.TimeoutExpired:
            return f"`codegraph init` timed out after {timeout} seconds"
        if init.returncode != 0:
            detail = init.stderr.strip() or init.stdout.strip()
            return f"`codegraph init` failed with exit code {init.returncode}: {detail}"
        # A run that indexed the same sha first left an identical tree there.
        with contextlib.suppress(OSError):
            build.rename(tree)
        return None
    finally:
        shutil.rmtree(build, ignore_errors=True)


def _evict(cache: Path, keep: int) -> None:
    """Deletes every tree but the `keep` most recently queried."""
    # ponytail: no lock, so a run can evict a tree another run is about to query; a lock file
    # in the cache when parallel verifications at many commits trip on it.
    trees = sorted(
        (p for p in cache.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )
    for stale in trees[keep:]:
        shutil.rmtree(stale, ignore_errors=True)


class TreeIndexError(Exception):
    pass


def indexed_tree(root: Path, repo_root: Path, sha: str, timeout: float | None = None) -> Path:
    """The directory holding the export of `sha` and its codegraph index, built on first use and
    kept for the `codegraph.cache_commits` most recently used commits."""
    cache = root / ".taskmanager" / "cache" / "codegraph"
    tree = cache / sha
    if not tree.is_dir():
        cache.mkdir(parents=True, exist_ok=True)
        # Keeps the exported trees out of git and out of the repository's own index.
        (cache / ".gitignore").write_text("*\n", encoding="utf-8")
        failure = _index_tree(repo_root, sha, tree, timeout)
        if failure is not None:
            raise TreeIndexError(failure)
    # A tree's mtime is when its commit was last queried, the order eviction reads. The
    # clock is read here because a filesystem's own touch can give two trees one tick.
    now = time.time_ns()
    os.utime(tree, ns=(now, now))
    _evict(cache, ConfigStore(root).resolve("codegraph.cache_commits").value)
    return tree


class VerificationEngine:
    def __init__(self, target_root: Path) -> None:
        self.root = Path(target_root)

    def verify_assertion(
        self,
        ver: NodeVerification,
        target_repo: str | None = None,
        ref: str | None = None,
        branch: str | None = None,
        timeout: int = VERIFY_TIMEOUT,
    ) -> VerificationResult:
        """With no `ref`, a path check or a codegraph query reads `<remote>/<branch>` (the default
        branch when none is named; the local branch with no remote), and a test command is
        handed that ref only when `branch` is named."""
        if ver.verification_type in RETIRED_VERIFICATIONS:
            return VerificationResult(
                ver.id,
                ver.target_path,
                ver.verification_type,
                False,
                retired_verification(ver.verification_type),
            )
        if ver.verification_type == VerificationType.CODEGRAPH_QUERY:
            return self._codegraph_at_ref(ver, target_repo or ".", ref, branch or DEFAULT_BRANCH)
        if target_repo and ver.verification_type in _PATH_VERIFICATION_TYPES:
            return self._verify_at_ref(ver, target_repo, ref, branch or DEFAULT_BRANCH)
        if ref is None and branch is not None:
            ref = self.landing_ref(target_repo, branch)
        return self._verify_in_tree(ver, ref, timeout)

    def landing_ref(self, target_repo: str | None, branch: str) -> str:
        """`<remote>/<branch>`, or the default branch's while `branch` does not exist yet."""
        repo_root = self.root / (target_repo or ".")
        remote, default = self._remote(target_repo), self._default(target_repo)
        # Fetched like the path checks read it, so a branch that exists only on the remote is
        # not taken for one nothing has created.
        gitops.fetch(repo_root, remote, branch)
        if _unborn(repo_root, remote, branch, default):
            branch = default
            gitops.fetch(repo_root, remote, branch)
        return gitops.tracking(remote, branch)

    def _remote(self, target_repo: str | None) -> str | None:
        return ConfigStore(self.root).branches().remote(target_repo)

    def _default(self, target_repo: str | None) -> str:
        return ConfigStore(self.root).branches().default_branch(target_repo)

    def _verify_at_ref(
        self, ver: NodeVerification, target_repo: str, ref: str | None, branch: str
    ) -> VerificationResult:
        repo_root, remote = self.root / target_repo, self._remote(target_repo)
        effective_ref, fetch_error = _resolve_ref(
            repo_root, target_repo, remote, ref, branch, self._default(target_repo)
        )
        mode_suffix = f" (git ref {effective_ref} in {target_repo})"

        if fetch_error is not None:
            return VerificationResult(
                verification_id=ver.id,
                target_path=ver.target_path,
                verification_type=ver.verification_type,
                passed=False,
                message=(
                    f"git fetch {remote} {branch} in {target_repo} failed, refusing to fall back "
                    f"to the working tree: {fetch_error}"
                ),
            )

        rel_path = _relative_to_repo(ver.target_path, target_repo)
        exists = _git(repo_root, "cat-file", "-e", f"{effective_ref}:{rel_path}").returncode == 0

        if ver.verification_type == VerificationType.FILE_EXISTS:
            if exists:
                return VerificationResult(
                    ver.id,
                    ver.target_path,
                    ver.verification_type,
                    True,
                    f"File exists{mode_suffix}",
                )
            return VerificationResult(
                ver.id,
                ver.target_path,
                ver.verification_type,
                False,
                f"File {ver.target_path} does not exist{mode_suffix}",
            )

        ref_resolves = (
            _git(
                repo_root, "rev-parse", "--verify", "--quiet", f"{effective_ref}^{{commit}}"
            ).returncode
            == 0
        )
        if not ref_resolves:
            return VerificationResult(
                ver.id,
                ver.target_path,
                ver.verification_type,
                False,
                f"Ref {effective_ref} does not resolve in {target_repo}; "
                f"file_absent fails closed{mode_suffix}",
            )
        if not exists:
            return VerificationResult(
                ver.id,
                ver.target_path,
                ver.verification_type,
                True,
                f"File absent{mode_suffix}",
            )
        return VerificationResult(
            ver.id,
            ver.target_path,
            ver.verification_type,
            False,
            f"File {ver.target_path} still exists{mode_suffix}",
        )

    def _codegraph_at_ref(
        self, ver: NodeVerification, target_repo: str, ref: str | None, branch: str
    ) -> VerificationResult:
        def result(passed: bool, message: str) -> VerificationResult:
            return VerificationResult(
                ver.id, ver.target_path, ver.verification_type, passed, message
            )

        try:
            regex = codegraph_regex(ver.expected_pattern)
            flags = codegraph_flags(ver.codegraph_query_json)
        except ValueError as e:
            return result(False, f"codegraph_query {ver.target_path!r} {e}")
        if shutil.which("codegraph") is None:
            return result(False, f"codegraph is not on PATH; install it: `{CODEGRAPH_INSTALL}`")
        repo_root = self.root / target_repo
        if not codegraph_index(repo_root).is_file():
            return result(
                False, f"{target_repo} has no codegraph index; run `codegraph init -y {repo_root}`"
            )

        remote = self._remote(target_repo)
        effective_ref, fetch_error = _resolve_ref(
            repo_root, target_repo, remote, ref, branch, self._default(target_repo)
        )
        if fetch_error is not None:
            return result(
                False,
                f"git fetch {remote} {branch} in {target_repo} failed, refusing to fall back to "
                f"the working tree: {fetch_error}",
            )
        mode_suffix = f" (git ref {effective_ref} in {target_repo})"
        sha = _git(
            repo_root, "rev-parse", "--verify", "--quiet", f"{effective_ref}^{{commit}}"
        ).stdout.strip()
        if not sha:
            return result(False, f"Ref {effective_ref} does not resolve in {target_repo}")

        try:
            tree = indexed_tree(self.root, repo_root, sha)
        except TreeIndexError as e:
            return result(False, f"{e}{mode_suffix}")

        query = run_in_group(
            ["codegraph", "query", *flags, "--json", "-p", str(tree), "--", ver.target_path]
        )
        if query.returncode != 0:
            detail = query.stderr.strip() or query.stdout.strip()
            return result(
                False,
                f"codegraph query failed with exit code {query.returncode}{mode_suffix}: {detail}",
            )
        if regex.search(query.stdout):
            return result(True, f"codegraph query matched /{regex.pattern}/{mode_suffix}")
        return result(
            False,
            f"codegraph query {ver.target_path!r} output does not match "
            f"/{regex.pattern}/{mode_suffix}",
        )

    def _verify_in_tree(
        self, ver: NodeVerification, ref: str | None = None, timeout: int = VERIFY_TIMEOUT
    ) -> VerificationResult:
        full_path = self.root / ver.target_path

        if ver.verification_type == VerificationType.FILE_EXISTS:
            if full_path.exists():
                return VerificationResult(
                    verification_id=ver.id,
                    target_path=ver.target_path,
                    verification_type=ver.verification_type,
                    passed=True,
                    message="File exists",
                )
            return VerificationResult(
                verification_id=ver.id,
                target_path=ver.target_path,
                verification_type=ver.verification_type,
                passed=False,
                message=f"File {ver.target_path} does not exist",
            )

        if ver.verification_type == VerificationType.FILE_ABSENT:
            if not full_path.exists():
                return VerificationResult(
                    verification_id=ver.id,
                    target_path=ver.target_path,
                    verification_type=ver.verification_type,
                    passed=True,
                    message="File absent",
                )
            return VerificationResult(
                verification_id=ver.id,
                target_path=ver.target_path,
                verification_type=ver.verification_type,
                passed=False,
                message=f"File {ver.target_path} still exists",
            )

        if ver.verification_type == VerificationType.TEST_COMMAND:
            command = ver.expected_pattern or ver.target_path
            if not command:
                return VerificationResult(
                    verification_id=ver.id,
                    target_path=ver.target_path,
                    verification_type=ver.verification_type,
                    passed=False,
                    message="No test command specified",
                )
            # A stored command string has no placeholder to rewrite, so the ref reaches it
            # through the environment; unset when there is none to hand it.
            env = None if ref is None else {**os.environ, "TM_VERIFY_REF": ref}
            # Its own process group, so a timeout kills what the shell started and not only the
            # shell, which would leave a child holding the pipes.
            proc = subprocess.Popen(
                command,
                cwd=self.root,
                env=env,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                return VerificationResult(
                    verification_id=ver.id,
                    target_path=ver.target_path,
                    verification_type=ver.verification_type,
                    passed=False,
                    message=f"Test command timed out after {timeout}s",
                    timed_out=True,
                )
            passed = proc.returncode == 0
            msg = (
                stdout.strip()
                or stderr.strip()
                or (
                    "Test command passed"
                    if passed
                    else f"Test command failed with exit code {proc.returncode}"
                )
            )
            return VerificationResult(
                verification_id=ver.id,
                target_path=ver.target_path,
                verification_type=ver.verification_type,
                passed=passed,
                message=msg,
            )

        return VerificationResult(
            verification_id=ver.id,
            target_path=ver.target_path,
            verification_type=ver.verification_type,
            passed=True,
            message="Verification passed",
        )

    def verify_all(
        self,
        verifications: list[NodeVerification],
        repo_for_node: Mapping[str, str | None] | None = None,
        ref: str | None = None,
        branch_for_node: Mapping[str, str] | None = None,
        timeout: int = VERIFY_TIMEOUT,
    ) -> list[VerificationResult]:
        repos, branches = repo_for_node or {}, branch_for_node or {}
        return [
            self.verify_assertion(
                v,
                target_repo=repos.get(v.node_id),
                ref=ref,
                branch=branches.get(v.node_id),
                timeout=timeout,
            )
            for v in verifications
        ]
