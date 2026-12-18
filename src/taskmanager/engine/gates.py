"""Gate commands, the failing set a JUnit report or a failing_pattern names, how many tests a
finished run ran, the reruns of failing ids, and the attribution of a red tip."""

import argparse
import glob
import hashlib
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Literal

from taskmanager.core.models import GateCase, GateRun
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.config import DEFAULT_REMOTE, ConfigStore, Gate

# The baseline cache stores this type; re-exported so callers share the one definition.
__all__ = ["GateCase", "GateRun"]

RED_TARGET = "red-target"
TAIL_CHARS = 4000
TIMEOUT_EXIT = 124
# The version of the id a junit testcase is read as; a baseline stored under another form is
# never read again, since its ids would never match.
FAILING_ID_FORM = 3
# More failing ids than this and a rerun would cost about what the full base run does.
RERUN_MAX = 100
FAILING_FILE = Path(".gate") / "failing.txt"
SLOWEST_KEPT = 50
# A coverage floor failure judges the tip's suite against a floor the base meets by
# construction, and `scripts/gate --rerun` reports it failing without running anything: at the
# base it reads as absent.
TIP_ONLY = "COVERAGE "

Attribution = Literal["push", "own_defect", "red_target", "unattributed"]

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def render(template: str, **values: str) -> str:
    """Each `{name}` given a value becomes it, shell-quoted, since the values are paths and ids
    spliced into a command line. Every other brace is the shell's:
    `${HOME}`, `awk '{print $1}'`, `find . -exec ls {} +`."""
    return _PLACEHOLDER.sub(
        lambda m: shlex.quote(values[m[1]]) if m[1] in values else m[0], template
    )


def template_hash(gate: Gate) -> str:
    """The baseline cache key: every gate field a run's result is read with, unrendered, and the
    form its ids are read in, so every node shares one baseline per sha and a changed report,
    count, pattern or id form runs it again."""
    fields = gate.model_dump_json(include={"command", "junit", "tests_ran", "failing_pattern"})
    return hashlib.sha256(f"{FAILING_ID_FORM}:{fields}".encode()).hexdigest()[:16]


def baseline_key(gate: Gate, cone: tuple[str, ...] | None) -> str:
    """`template_hash` for a full checkout; for a cone, that and the cone's directories, since a
    base run in one cone says nothing about another's file set."""
    if cone is None:
        return template_hash(gate)
    text = template_hash(gate) + "\n" + "\n".join(sorted(cone))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def proved(
    cache: CacheRepository,
    repo_dir: Path,
    repo: str,
    gate: Gate,
    cone: tuple[str, ...] | None,
    head: str,
) -> bool:
    """Whether a baseline of `gate` that ran tests sits at `head` or a commit `head` contains. A
    gate that counts no test proves by having run; a stored count of 0, or an unknown one where
    the gate counts, proves nothing."""
    for sha, tests_ran in cache.baselines(repo, baseline_key(gate, cone)):
        ran = not counts_tests(gate) if tests_ran is None else tests_ran > 0
        if ran and gitops.is_ancestor(repo_dir, sha, head):
            return True
    return False


def _reports(cwd: Path, junit_glob: str | None) -> list[Path]:
    if not junit_glob:
        return []
    # root_dir keeps a `[`, `*` or `?` in the worktree's own path from being read as a pattern.
    return sorted(cwd / p for p in glob.glob(junit_glob, root_dir=cwd, recursive=True))


def case_id(cwd: Path, classname: str, name: str, file: str | None) -> str:
    """`<file>::<Class>::<name>`, the form a runner reruns, when the testcase names its file,
    the class parts being the classname's segments past the file's module path; otherwise
    `<classname>::<name>`. A file named absolutely under `cwd` reads relative to it, however either is spelled (`..`, a
    symlink), so a tip and
    a base run in two worktrees name one test alike."""
    if not file:
        return f"{classname}::{name}"
    path = Path(file)
    if path.is_absolute():
        resolved = path.resolve()
        if resolved.is_relative_to(root := cwd.resolve()):
            path = resolved.relative_to(root)
    module = ".".join(path.with_suffix("").parts)
    # A classname that is not the module's own path (node names its suite) carries no class.
    past = classname.removeprefix(f"{module}.") if classname.startswith(f"{module}.") else ""
    return "::".join([path.as_posix(), *([past.replace(".", "::")] if past else []), name])


def _cases(cwd: Path, reports: list[Path]) -> tuple[list[GateCase], int]:
    """The testcases that ran, and how many more the reports name as skipped: a skipped case
    ran nothing, so it neither passes, fails nor counts."""
    cases: list[GateCase] = []
    skipped = 0
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):
            if case.find("skipped") is not None:
                skipped += 1
                continue
            name = case.get("name", "")
            try:
                seconds = float(case.get("time") or 0)
            except ValueError:
                seconds = 0.0
            failed = case.find("failure") is not None or case.find("error") is not None
            ident = case_id(cwd, case.get("classname", ""), name, case.get("file"))
            cases.append(GateCase(ident, name, seconds, failed))
    return cases, skipped


def failing_ids(output: str, failing_pattern: str | None) -> frozenset[str]:
    """The test ids `failing_pattern` reads from `output`."""
    return _matched(output, failing_pattern)


def _matched(output: str, failing_pattern: str | None) -> frozenset[str]:
    if not failing_pattern:
        return frozenset()
    return frozenset(m[1] for m in re.finditer(failing_pattern, output, re.MULTILINE) if m[1])


def counts_tests(gate: Gate) -> bool:
    """Whether a finished run of `gate` says how many tests it ran: a report or a count pattern
    is declared."""
    return gate.junit is not None or gate.tests_ran is not None


def _counted(
    cwd: Path,
    output: str,
    reports: list[Path],
    read: tuple[list[GateCase], int] | None,
    junit_glob: str | None,
    tests_ran: str | None,
) -> tuple[int | None, str | None]:
    """The tests a finished run ran, and why it ran none; a count tm could not read is none.
    No count when the gate declares neither a report nor a count pattern."""
    count: int | None = None
    if junit_glob:
        if not reports:
            return 0, f"no test report matches {junit_glob}"
        names = ", ".join(str(report.relative_to(cwd)) for report in reports)
        if read is None:
            return 0, f"test report {names} could not be read"
        cases, skipped = read
        if not cases and skipped:
            return 0, f"test report {names} holds {skipped} tests, every one skipped"
        if not cases:
            return 0, f"test report {names} holds 0 tests"
        count = len(cases)
    if tests_ran:
        found = re.search(tests_ran, output, re.MULTILINE)
        if found is None or not found[1].isdigit():
            return 0, f"the gate's output never matched tests_ran {tests_ran!r} with a count"
        if int(found[1]) == 0:
            return 0, f"the gate ran 0 tests (tests_ran {tests_ran!r})"
        count = int(found[1]) if count is None else count
    return count, None


def keep_output(log: Path | None, label: str, output: str) -> None:
    if log is None:
        return
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as out:
        out.write(f"=== gate {label} red ===\n{output}\n")


def run_gate(
    command: str,
    cwd: Path,
    timeout: int,
    junit_glob: str | None,
    tests_ran: str | None = None,
    failing_pattern: str | None = None,
    log: Path | None = None,
    label: str = "",
    wrapper: Sequence[str] = (),
) -> GateRun:
    """`command` runs as `wrapper` followed by `sh -c command`. A red run appends its whole
    output to `log` under a `label` header; `GateRun.tail` keeps only the end of it."""
    # A report an earlier run left in this worktree would be read as this run's.
    for stale in _reports(cwd, junit_glob):
        stale.unlink()
    started = time.monotonic()
    proc = subprocess.Popen(
        [*wrapper, "sh", "-c", command],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # The gate's own children would outlive a kill of the shell alone and hold its pipe.
        os.killpg(proc.pid, signal.SIGKILL)
        output, _ = proc.communicate()
        keep_output(log, label, f"{output}\ntimed out after {timeout}s")
        return GateRun(
            TIMEOUT_EXIT,
            None,
            f"{output}\ntimed out after {timeout}s"[-TAIL_CHARS:],
            seconds=time.monotonic() - started,
            timed_out=True,
        )
    except BaseException:
        # The gate is a session of its own, so the signal that stops the landing never reaches it.
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        # The traceback keeps this frame and its Popen alive until a collection, so the pipe
        # would stay open past the run.
        assert proc.stdout is not None
        proc.stdout.close()
        raise
    seconds = time.monotonic() - started
    if proc.returncode != 0:
        keep_output(log, label, output)
    reports = _reports(cwd, junit_glob)
    read: tuple[list[GateCase], int] | None
    try:
        read = _cases(cwd, reports)
    except ET.ParseError:
        read = None
    cases = None if read is None else read[0]
    failing: frozenset[str] | None = None
    if reports and cases is not None:
        failing = frozenset(c.id for c in cases if c.failed)
    matched = _matched(output, failing_pattern)
    if matched:
        failing = (failing or frozenset()) | matched
    if proc.returncode != 0 and not failing:
        # A red run whose report and pattern name no failure failed where neither looks (a
        # build, a crash), so its set says nothing about which tests broke.
        failing = None
    count, no_tests = _counted(cwd, output, reports, read, junit_glob, tests_ran)
    return GateRun(
        proc.returncode,
        failing,
        output[-TAIL_CHARS:],
        no_tests,
        seconds=seconds,
        cases=tuple(cases or ()),
        tests_ran=count,
    )


def write_failing(worktree: Path, ids: Iterable[str]) -> Path:
    """The file `{failing}` names: one id per line, so no id rides in the command line."""
    path = worktree / FAILING_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{i}\n" for i in sorted(ids)), encoding="utf-8")
    return path


def outcomes(run: GateRun, ids: Iterable[str]) -> dict[str, bool]:
    """Whether each of `ids` failed in a rerun, read from its testcase, or from the gate's
    pattern for an id it prints; an id the rerun reported nothing for is left out, absent."""
    found: dict[str, bool] = {}
    for case in run.cases:
        # A step's id (`GATE <step>`) comes back as a testcase's name, not its file form.
        for key in (case.id, case.name):
            found[key] = found.get(key, False) or case.failed
    named = run.failing or frozenset()
    return {i: (i in named or found[i]) for i in ids if i in named or i in found}


def could_not_run(run: GateRun) -> bool:
    """A red rerun that reported no testcase and named no failure never ran the ids."""
    return run.exit_code != 0 and not run.cases and not run.failing


def slowest(run: GateRun, count: int = SLOWEST_KEPT) -> list[tuple[str, float]]:
    ranked = sorted(run.cases, key=lambda c: (-c.seconds, c.id))[:count]
    return [(c.id, c.seconds) for c in ranked]


def attribute(tip: GateRun, base: GateRun) -> Attribution:
    if tip.exit_code == 0:
        return "push"
    if base.exit_code == 0:
        return "own_defect"
    if tip.failing is None or base.failing is None:
        return "unattributed"
    if tip.failing - base.failing:
        return "own_defect"
    if tip.failing < base.failing:
        return "push"
    return "red_target"


def parent_failures(
    tip: GateRun, parents: Mapping[str, GateRun]
) -> tuple[frozenset[str], dict[str, frozenset[str]]] | None:
    """A merge's red tip split by who owns each failure: the ids no parent fails (the merge's
    own) and, per parent, the ids it already fails. None when the tip or a red parent names no
    failing set, so nothing can be attributed."""
    if tip.failing is None:
        return None
    held: dict[str, frozenset[str]] = {}
    for name, run in parents.items():
        failing = frozenset() if run.exit_code == 0 else run.failing
        if failing is None:
            return None
        held[name] = tip.failing & failing
    new = tip.failing.difference(*(run.failing or frozenset() for run in parents.values()))
    return new, {name: ids for name, ids in held.items() if ids}


def red_target_cleared(
    cache: CacheRepository,
    repo_dir: Path,
    repo: str,
    sha: str,
    template_hash: str,
    target: str,
    *,
    remote: bool,
    remote_name: str | None = DEFAULT_REMOTE,
) -> bool:
    """What a landing parked on a red target waits on: the target (a top branch read on
    `remote_name`, or locally in a repository with none, when `remote`; else a local container
    branch) moved past `sha`, and the baseline at the new sha, if one ran, no longer fails the
    parked set. An unreadable target is not cleared."""
    current = (
        gitops.ls_remote(repo_dir, remote_name, f"refs/heads/{target}")[0]
        if remote
        else gitops.rev_parse(repo_dir, f"refs/heads/{target}")
    )
    if not current or current == sha:
        return False
    parked = cache.get_baseline(repo, sha, template_hash)
    later = cache.get_baseline(repo, current, template_hash)
    if parked is None or parked.failing is None or later is None or later.failing is None:
        return True
    if later.exit_code == 0:
        return True
    return not parked.failing <= later.failing


def clear_red_targets(nodes: NodeRepository, node_id: str) -> None:
    """Ends a parked landing's wait on its red target: the node's next landing parks again if
    the target is still red."""
    for cond in nodes.get_conditions(node_id):
        if cond.needs.startswith(RED_TARGET):
            nodes.remove_condition(node_id, cond.idx)


def red_target_command(
    root: Path, repo: str, sha: str, template_hash: str, target: str, *, remote: bool
) -> str:
    """The condition command tm stores for a parked landing: tm itself evaluating the rule."""
    parts = [sys.executable, "-m", "taskmanager.engine.gates", RED_TARGET, "--root", str(root)]
    parts += ["--repo", repo, "--sha", sha, "--template-hash", template_hash, "--target", target]
    parts += ["--remote" if remote else "--local"]
    return " ".join(shlex.quote(part) for part in parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m taskmanager.engine.gates")
    commands = parser.add_subparsers(dest="command", required=True)
    red = commands.add_parser(RED_TARGET, help="exit 0 once a parked red target has cleared")
    red.add_argument("--root", type=Path, required=True)
    red.add_argument("--repo", required=True)
    red.add_argument("--sha", required=True)
    red.add_argument("--template-hash", required=True)
    red.add_argument("--target", default="main")
    read = red.add_mutually_exclusive_group()
    read.add_argument(
        "--remote", action="store_true", help="read the target on the repository's remote"
    )
    read.add_argument("--local", action="store_true", help="read the target in the clone")
    args = parser.parse_args(argv)
    # A condition stored by a tm that named neither flag read only `main`, on its remote.
    remote = args.remote or (not args.local and args.target == "main")
    with DatabaseManager(args.root / ".taskmanager") as db:
        cleared = red_target_cleared(
            CacheRepository(db),
            args.root / args.repo,
            args.repo,
            args.sha,
            args.template_hash,
            args.target,
            remote=remote,
            remote_name=ConfigStore(args.root).branches().remote(args.repo),
        )
    return 0 if cleared else 1


if __name__ == "__main__":
    sys.exit(main())
