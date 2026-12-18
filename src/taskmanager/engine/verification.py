import contextlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.config import DEFAULT_BRANCH, VERIFY_TIMEOUT, ConfigStore
from taskmanager.engine.doctor import CODEGRAPH_INSTALL, codegraph_index
from taskmanager.engine.gates import TAIL_CHARS
from taskmanager.engine.row_venv import prepare, row_env


@dataclass
class VerificationResult:
    verification_id: int | None
    target_path: str
    verification_type: VerificationType
    passed: bool
    message: str
    # Ran out of time, which says nothing about the code under test.
    timed_out: bool = False
    # The row's own wall seconds and start, which only a row that ran holds: a row the budget
    # never started has neither, and a cached pass has the earlier run's seconds and no start.
    seconds: float | None = None
    started_at: datetime | None = None
    # The pass on this commit was recorded by an earlier run, which took `seconds`.
    cached: bool = False
    # The verification id of the row whose run this one reports: an identical row in the same run.
    shared: int | None = None
    # The commit the row read, None when its ref resolves to none.
    commit_sha: str | None = None


def result_line(r: VerificationResult) -> str:
    """`PASS test_command <label> (cached, 4.2 s): <message>`, or `(shared with #7, 4.2 s)`; a
    result that holds no seconds shows none."""
    took = "" if r.seconds is None else f"{r.seconds:.1f} s"
    lead = "cached, " if r.cached else f"shared with #{r.shared}, " if r.shared is not None else ""
    timing = f" ({lead}{took})" if took or lead else ""
    status = "PASS" if r.passed else "FAIL"
    return f"{status} {r.verification_type} {r.target_path}{timing}: {r.message}"


def _header(r: VerificationResult) -> str:
    return result_line(replace(r, message="")).removesuffix(": ")


def brief_line(r: VerificationResult) -> str:
    """A passed row is its header alone; a failed row keeps its message, cut to its last
    `TAIL_CHARS` characters from a line start when it is longer."""
    if r.passed:
        return _header(r)
    if len(r.message) <= TAIL_CHARS:
        return result_line(r)
    tail = r.message[-TAIL_CHARS:]
    if (cut := tail.find("\n")) != -1 and r.message[-TAIL_CHARS - 1] != "\n":
        tail = tail[cut + 1 :]
    return f"{_header(r)}: [output cut to its last {len(tail)} characters]\n{tail}"


def brief_report(results: list[VerificationResult]) -> str:
    return "\n".join(brief_line(r) for r in results)


def full_report(results: list[VerificationResult]) -> str:
    return "\n".join(result_line(r) for r in results)


_ROW_START = re.compile(r"^(?:PASS|FAIL) \S+ ", re.MULTILINE)


def failed_rows(report: str) -> list[str]:
    """The output of each failed row of a report of `result_line`s, from the first `: ` of its
    line, which a row's label holds none of in practice."""
    starts = [m.start() for m in _ROW_START.finditer(report)]
    rows = [report[a:b] for a, b in zip(starts, [*starts[1:], len(report)], strict=True)]
    return [row.partition(": ")[2] for row in rows if row.startswith("FAIL ")]


class Clock(Protocol):
    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(tz=UTC)

    def monotonic(self) -> float:
        return time.monotonic()


# Seconds the pool waits for a row to end before it reads the clock again.
_POLL: float = 0.05


class _Pool:
    """What the rows of one `verify_all` share: how many run, and the switch that kills them once
    the node's seconds are spent."""

    def __init__(self, budget: int | None) -> None:
        self.budget = budget
        self.cond = threading.Condition()
        self.running = 0
        self.spent = False
        self.procs: dict[int, subprocess.Popen[str]] = {}

    def spend(self) -> None:
        """Called under `cond`."""
        self.spent = True
        for proc in self.procs.values():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

    def spent_message(self, started: bool) -> str:
        return (
            f"{'timed out' if started else 'not run'}: verification budget of {self.budget} s spent"
        )


# Types that parsed Python only. No write accepts them; a stored one, read from an older estate
# or export, fails naming the language-neutral check.
RETIRED_VERIFICATIONS = frozenset({VerificationType.SYMBOL_SIGNATURE, VerificationType.AST_EXPORT})


def retired_verification(verification_type: VerificationType) -> str:
    return (
        f"{verification_type} is retired, it parsed Python only; check the file with a "
        "test_command: git -C <repo> grep -qE '<regex>' \"${TM_VERIFY_REF:-origin/main}\" -- <path>"
    )


_PATH_VERIFICATION_TYPES = frozenset(
    {VerificationType.FILE_EXISTS, VerificationType.FILE_ABSENT, VerificationType.FILE_CONTAINS}
)


def content_regex(pattern: str | None) -> re.Pattern[str]:
    """A file_contains row's `expected_pattern`, compiled; a ValueError says why it cannot judge."""
    if not pattern:
        raise ValueError("has no expected_pattern, the regex the file must match")
    try:
        return re.compile(pattern, re.MULTILINE)
    except re.error as e:
        raise ValueError(f"has an expected_pattern that is not a regex: {e}") from None


def row_option_error(ver: NodeVerification) -> str | None:
    """Why a row's pattern or counting options cannot judge, or None."""
    where = f"{ver.node_id}: {ver.verification_type} {ver.target_path!r}"
    if ver.verification_type == VerificationType.FILE_CONTAINS:
        try:
            content_regex(ver.expected_pattern)
        except ValueError as e:
            return f"{where} {e}"
    if ver.verification_type != VerificationType.TEST_COMMAND:
        return None
    try:
        options = json.loads(ver.codegraph_query_json or "{}")
    except ValueError:
        return None
    if not isinstance(options, dict) or not {"count_pattern", "min_tests"} & options.keys():
        return None
    if not {"count_pattern", "min_tests"} <= options.keys():
        return f"{where} sets count_pattern and min_tests together, or neither"
    try:
        groups = re.compile(options["count_pattern"], re.MULTILINE).groups
    except re.error, TypeError:
        return f"{where} has a count_pattern that is not a regex"
    if groups != 1:
        return f"{where} has a count_pattern with {groups} groups, it needs exactly one"
    floor = options["min_tests"]
    if isinstance(floor, bool) or not isinstance(floor, int) or floor < 1:
        return f"{where} has a min_tests that is not a whole number of at least 1"
    return None


def count_failure(ver: NodeVerification, output: str) -> str | None:
    """Why the test count a passing command printed misses the row's floor, or None when the
    row sets none or the count meets it. The last match is read: a runner prints its total
    last."""
    pattern, floor = ver.count_pattern, ver.min_tests
    if pattern is None or floor is None:
        return None
    last = None
    for last in re.finditer(pattern, output, re.MULTILINE):
        pass
    digits = last.group(1) if last else None
    if digits is None or not digits.isdigit():
        return f"count_pattern /{pattern}/ read no test count from the output"
    if int(digits) < floor:
        return f"{digits} tests ran, fewer than min_tests {floor}"
    return None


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
    def __init__(
        self,
        target_root: Path,
        cache: CacheRepository | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.root = Path(target_root)
        # With none, every row runs.
        self.cache = cache
        self.clock: Clock = clock or SystemClock()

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
        return self._verify_in_tree(ver, ref, timeout, target_repo)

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

        if ver.verification_type == VerificationType.FILE_CONTAINS:
            try:
                regex = content_regex(ver.expected_pattern)
            except ValueError as e:
                return VerificationResult(
                    ver.id, ver.target_path, ver.verification_type, False, str(e)
                )
            if not exists:
                return VerificationResult(
                    ver.id,
                    ver.target_path,
                    ver.verification_type,
                    False,
                    f"File {ver.target_path} does not exist{mode_suffix}",
                )
            shown = _git(repo_root, "show", f"{effective_ref}:{rel_path}")
            return self._contains_result(ver, regex, shown.stdout, mode_suffix)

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

    @staticmethod
    def _contains_result(
        ver: NodeVerification, regex: re.Pattern[str], text: str, mode_suffix: str
    ) -> VerificationResult:
        found = regex.search(text) is not None
        message = (
            f"File matches /{regex.pattern}/{mode_suffix}"
            if found
            else f"File {ver.target_path} does not match /{regex.pattern}/{mode_suffix}"
        )
        return VerificationResult(ver.id, ver.target_path, ver.verification_type, found, message)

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
        self,
        ver: NodeVerification,
        ref: str | None = None,
        timeout: int = VERIFY_TIMEOUT,
        repo: str | None = None,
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

        if ver.verification_type == VerificationType.FILE_CONTAINS:
            try:
                regex = content_regex(ver.expected_pattern)
            except ValueError as e:
                return VerificationResult(
                    ver.id, ver.target_path, ver.verification_type, False, str(e)
                )
            if not full_path.is_file():
                return VerificationResult(
                    ver.id,
                    ver.target_path,
                    ver.verification_type,
                    False,
                    f"File {ver.target_path} does not exist",
                )
            return self._contains_result(
                ver, regex, full_path.read_text(encoding="utf-8", errors="replace"), ""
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

        return self._run_test_command(ver, ref, timeout, repo=repo)

    def _run_test_command(
        self,
        ver: NodeVerification,
        ref: str | None,
        timeout: int,
        pool: _Pool | None = None,
        repo: str | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> VerificationResult:
        if not ver.tree:
            return self._spawn_test_command(ver, ref, timeout, pool, self.root, extra_env)
        if ref is None:
            return VerificationResult(
                ver.id,
                ver.target_path,
                ver.verification_type,
                False,
                "A tree row needs a ref to check out",
            )
        repo_root = self.root / (repo or ".")
        parent = Path(tempfile.mkdtemp(prefix="tm-verify-tree-"))
        tree = parent / "tree"
        try:
            added = _git(repo_root, "worktree", "add", "--detach", str(tree), ref)
            if added.returncode != 0:
                return VerificationResult(
                    ver.id,
                    ver.target_path,
                    ver.verification_type,
                    False,
                    f"Could not check out {ref} in {repo or '.'}: {added.stderr.strip()}",
                )
            return self._spawn_test_command(ver, ref, timeout, pool, tree, extra_env)
        finally:
            _git(repo_root, "worktree", "remove", "--force", str(tree))
            shutil.rmtree(parent, ignore_errors=True)

    def _spawn_test_command(
        self,
        ver: NodeVerification,
        ref: str | None,
        timeout: int,
        pool: _Pool | None,
        cwd: Path,
        extra_env: Mapping[str, str] | None = None,
    ) -> VerificationResult:
        command = ver.expected_pattern or ver.target_path

        def result(passed: bool, message: str, timed_out: bool = False) -> VerificationResult:
            return VerificationResult(
                verification_id=ver.id,
                target_path=ver.target_path,
                verification_type=ver.verification_type,
                passed=passed,
                message=message,
                timed_out=timed_out,
            )

        if not command:
            return result(False, "No test command specified")
        # A stored command string has no placeholder to rewrite, so the ref reaches it
        # through the environment; unset when there is none to hand it.
        env = None if ref is None else {**os.environ, "TM_VERIFY_REF": ref, **(extra_env or {})}
        # Its own process group, so a timeout kills what the shell started and not only the
        # shell, which would leave a child holding the pipes.
        proc = subprocess.Popen(
            [*ConfigStore(self.root).wrapper(), "sh", "-c", command],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if pool is not None:
            with pool.cond:
                pool.procs[proc.pid] = proc
                if pool.spent:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return result(False, f"Test command timed out after {timeout}s", timed_out=True)
        finally:
            if pool is not None:
                with pool.cond:
                    pool.procs.pop(proc.pid, None)
        if pool is not None and pool.spent and proc.returncode == -signal.SIGKILL:
            return result(False, pool.spent_message(started=True), timed_out=True)
        passed = proc.returncode == 0
        if passed and (short := count_failure(ver, f"{stdout}\n{stderr}")):
            return result(False, short)
        return result(
            passed,
            "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
            or (
                "Test command passed"
                if passed
                else f"Test command failed with exit code {proc.returncode}"
            ),
        )

    def verify_all(
        self,
        verifications: list[NodeVerification],
        repo_for_node: Mapping[str, str | None] | None = None,
        ref: str | None = None,
        branch_for_node: Mapping[str, str] | None = None,
        timeout: int = VERIFY_TIMEOUT,
        jobs: int = 1,
        budget: int | None = None,
        clock: Clock | None = None,
        ref_for_node: Mapping[str, str | None] | None = None,
    ) -> list[VerificationResult]:
        """Each row's result, in row order. Path and codegraph rows run first, one after the
        other, since `indexed_tree` builds and evicts its cache with no lock; the `test_command`
        rows then run `jobs` at a time. A row that passed on its commit's tree is reported from
        the cache instead of run. With `budget`, the seconds the whole set may take, rows still
        running when they are spent are killed and rows not yet started do not run; both count
        as timed out. Each result names the commit its row read."""
        clock = clock or self.clock
        repos, branches, refs = repo_for_node or {}, branch_for_node or {}, ref_for_node or {}
        started = clock.monotonic()
        results: dict[int, VerificationResult] = {}
        landings: dict[tuple[str | None, str], str] = {}

        def resolved(repo: str | None, branch: str | None, at: str | None) -> str | None:
            if at is None and branch is not None:
                return landings.setdefault((repo, branch), self.landing_ref(repo, branch))
            return at

        pooled: list[tuple[int, NodeVerification, str | None, str | None]] = []
        trees: dict[int, str] = {}
        for i, v in enumerate(verifications):
            repo, branch = repos.get(v.node_id), branches.get(v.node_id)
            at = refs.get(v.node_id, ref)
            if v.verification_type != VerificationType.TEST_COMMAND:
                row_start, began = clock.now(), clock.monotonic()
                done = self.verify_assertion(v, repo, at, branch, timeout)
                took = round(clock.monotonic() - began, 1)
                sha = self._commit(repo, resolved(repo, branch, at))
                results[i] = replace(done, seconds=took, started_at=row_start, commit_sha=sha)
                continue
            at = resolved(repo, branch, at)
            sha = self._commit(repo, at)
            if sha is not None and (tree := gitops.tree_of(self.root / (repo or "."), sha)):
                trees[i] = tree
            seconds = self._passed_seconds(repo, trees.get(i), v)
            if seconds is not None:
                results[i] = VerificationResult(
                    v.id,
                    v.target_path,
                    v.verification_type,
                    True,
                    "Test command passed",
                    seconds=seconds,
                    cached=True,
                    commit_sha=sha,
                )
                continue
            pooled.append((i, v, at, sha))
        firsts: dict[tuple[str, str, str], int] = {}
        folded: dict[int, int] = {}
        unique: list[tuple[int, NodeVerification, str | None, str | None]] = []
        for entry in pooled:
            i, v = entry[0], entry[1]
            if i not in trees:
                unique.append(entry)
                continue
            key = (repos.get(v.node_id) or ".", trees[i], v.row_key)
            if key in firsts:
                folded[i] = firsts[key]
            else:
                firsts[key] = i
                unique.append(entry)
        pool = _Pool(budget)
        scratch: list[Path] = []
        try:
            venvs = self._row_venvs(unique, repos, scratch, timeout, budget, clock, started)
            ran = self._run_pool(unique, pool, jobs, timeout, clock, started, repos, venvs)
        finally:
            for directory in scratch:
                shutil.rmtree(directory, ignore_errors=True)
        for (i, v, _, sha), done in zip(unique, ran, strict=True):
            results[i] = replace(done, commit_sha=sha)
            if done.passed and self.cache is not None and i in trees and done.seconds is not None:
                self._record_pass(self.cache, repos.get(v.node_id), trees[i], v, done.seconds)
        shas = {j: sha for j, _, _, sha in pooled}
        for i, first in folded.items():
            results[i] = replace(
                results[first],
                verification_id=verifications[i].id,
                target_path=verifications[i].target_path,
                verification_type=verifications[i].verification_type,
                shared=verifications[first].id,
                commit_sha=shas[i],
            )
        return [results[i] for i in range(len(verifications))]

    def _run_pool(
        self,
        work: list[tuple[int, NodeVerification, str | None, str | None]],
        pool: _Pool,
        jobs: int,
        timeout: int,
        clock: Clock,
        started: float,
        repos: Mapping[str, str | None],
        venvs: Mapping[tuple[str | None, str], Path] | None = None,
    ) -> list[VerificationResult]:
        """Runs `work`, at most `jobs` rows at once, each on its own thread; every thread is
        joined before this returns."""
        done: dict[int, VerificationResult] = {}
        pending = deque(range(len(work)))
        threads: list[threading.Thread] = []
        failures: list[BaseException] = []

        def run(n: int) -> None:
            _, v, at, sha = work[n]
            repo = repos.get(v.node_id)
            venv = (venvs or {}).get((repo, sha)) if sha is not None else None
            row_start, began = clock.now(), clock.monotonic()
            try:
                row = self._run_test_command(
                    v, at, timeout, pool, repo, row_env(venv) if venv else None
                )
                seconds = round(clock.monotonic() - began, 1)
            except Exception as exc:  # noqa: BLE001 -- re-raised on the caller's thread
                with pool.cond:
                    failures.append(exc)
                    pool.running -= 1
                    pool.cond.notify_all()
                return
            with pool.cond:
                done[n] = replace(row, seconds=seconds, started_at=row_start)
                pool.running -= 1
                pool.cond.notify_all()

        with pool.cond:
            while pending or pool.running:
                if (
                    pool.budget is not None
                    and not pool.spent
                    and clock.monotonic() - started >= pool.budget
                ):
                    pool.spend()
                if pool.spent:
                    for n in pending:
                        v = work[n][1]
                        done[n] = VerificationResult(
                            v.id,
                            v.target_path,
                            v.verification_type,
                            False,
                            pool.spent_message(started=False),
                            timed_out=True,
                        )
                    pending.clear()
                while pending and pool.running < jobs:
                    pool.running += 1
                    thread = threading.Thread(target=run, args=(pending.popleft(),))
                    threads.append(thread)
                    thread.start()
                pool.cond.wait(timeout=_POLL)
        for thread in threads:
            thread.join()
        if failures:
            raise failures[0]
        return [done[n] for n in range(len(work))]

    def _row_venvs(
        self,
        work: list[tuple[int, NodeVerification, str | None, str | None]],
        repos: Mapping[str, str | None],
        scratch: list[Path],
        timeout: int,
        budget: int | None,
        clock: Clock,
        started: float,
    ) -> dict[tuple[str | None, str], Path]:
        """One venv per commit that two or more of `work` run at, prepared before any row starts;
        each directory made is appended to `scratch` for the caller to remove."""
        counts: dict[tuple[str | None, str], int] = {}
        for _, v, _, sha in work:
            if sha is not None:
                key = (repos.get(v.node_id), sha)
                counts[key] = counts.get(key, 0) + 1
        venvs: dict[tuple[str | None, str], Path] = {}
        for (repo, sha), count in counts.items():
            if count < 2:
                continue
            into = Path(tempfile.mkdtemp(prefix="tm-row-venv-"))
            scratch.append(into)
            left = (
                timeout if budget is None else max(1, int(budget - (clock.monotonic() - started)))
            )
            venv = prepare(self.root / (repo or "."), sha, into, min(timeout, left))
            if venv is not None:
                venvs[(repo, sha)] = venv
        return venvs

    def _commit(self, repo: str | None, ref: str | None) -> str | None:
        """The commit `ref` resolves to, the one a result is recorded against; None with no ref,
        or one that resolves to nothing."""
        if ref is None:
            return None
        return gitops.rev_parse(self.root / (repo or "."), ref) or None

    def _passed_seconds(
        self, repo: str | None, tree: str | None, ver: NodeVerification
    ) -> float | None:
        """A cache that cannot be read costs the row a run, never its result."""
        if self.cache is None or tree is None:
            return None
        try:
            return self.cache.get_verify_pass(repo or ".", tree, ver.row_key)
        except (sqlite3.Error, OSError) as exc:
            print(
                f"could not read the cached pass of {ver.node_id}: "
                f"{ver.verification_type} {ver.target_path}: {exc}; running it",
                file=sys.stderr,
            )
            return None

    def _record_pass(
        self,
        cache: CacheRepository,
        repo: str | None,
        tree: str,
        ver: NodeVerification,
        seconds: float,
    ) -> None:
        try:
            cache.put_verify_pass(repo or ".", tree, ver.row_key, seconds)
        except (sqlite3.Error, OSError) as exc:
            print(
                f"could not cache the pass of {ver.node_id}: "
                f"{ver.verification_type} {ver.target_path}: {exc}; its result stands",
                file=sys.stderr,
            )
