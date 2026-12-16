"""The codegraph lines a claim prints."""

import fcntl
import json
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from typing import Final

from taskmanager.engine import git as gitops
from taskmanager.engine.doctor import CODEGRAPH_INSTALL, codegraph_index
from taskmanager.engine.verification import run_in_group

# Seconds a claim waits on one codegraph call before it reports codegraph unavailable.
CODEGRAPH_TIMEOUT: Final = 120


# Seconds a claim waits on all its codegraph work together: well under the 600 s a runner waits
# for `tm task start`.
CODEGRAPH_BUDGET: Final = 300


# `init -y` took 15 s on a 650-file service and 19 s on a 1,150-file one; the rest is headroom for
# a slower or busier host.
CODEGRAPH_INIT_TIMEOUT: Final = 300


# `codegraph node --symbols-only` lists one symbol per line as "- `name` (kind) ...".
_SYMBOL_LINE = re.compile(r"^- `([^`]+)` \((\w+)\)", re.MULTILINE)


# Its first line ends "used by N files: a.py, b.py", with "+N more" past the eighth, or with
# _NO_USERS.
_USED_BY = re.compile(r"used by \d+ files?: (.+)$")


_NO_USERS: Final = "no other indexed file depends on it"


class CodegraphUnavailable(Exception):
    pass


def _left(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.0)


def _codegraph(*args: str, deadline: float, timeout: float | None = None) -> str:
    limit = min(timeout or CODEGRAPH_TIMEOUT, _left(deadline))
    try:
        run = run_in_group(["codegraph", *args], limit)
    except subprocess.TimeoutExpired as exc:
        raise CodegraphUnavailable(f"{args[0]} timed out after {limit:g} s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodegraphUnavailable(f"{args[0]} could not run ({type(exc).__name__})") from exc
    if run.returncode != 0:
        detail = run.stderr.strip() or run.stdout.strip()
        raise CodegraphUnavailable(
            f"codegraph {args[0]} failed with exit code {run.returncode}: {detail}"
        )
    return run.stdout


@contextmanager
def _exclusive(lock: Path, deadline: float) -> Iterator[None]:
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as held:
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not _left(deadline):
                    raise CodegraphUnavailable("init lock wait timed out") from None
                time.sleep(0.05)
        yield


def _init_once(checkout: Path, lock: Path, deadline: float) -> None:
    """Indexes `checkout` unless it has an index. Claims are separate processes, so the check and
    the init run under one lock: the claim that waits finds the first one's index."""
    if codegraph_index(checkout).is_file():
        return
    with _exclusive(lock, deadline):
        if codegraph_index(checkout).is_file():
            return
        _codegraph("init", "-y", str(checkout), deadline=deadline, timeout=CODEGRAPH_INIT_TIMEOUT)
        if not codegraph_index(checkout).is_file():
            raise CodegraphUnavailable(f"codegraph init left no index in {checkout}")


def _seed_index(checkout: Path, worktree: Path, deadline: float) -> None:
    """codegraph answers a path from the nearest `.codegraph/` above it, so a worktree cut inside
    its checkout would answer from the checkout's tree. The index stores repository-relative
    paths, so a copy synced in the worktree answers for it, in a fraction of a fresh init."""
    if shutil.which("codegraph") is None:
        raise CodegraphUnavailable(f"codegraph is not on PATH; install it: `{CODEGRAPH_INSTALL}`")
    index, seeded = codegraph_index(checkout), codegraph_index(worktree)
    try:
        seeded.parent.mkdir(exist_ok=True)
        # SQLite's backup copies one consistent state even while a codegraph daemon writes.
        with closing(sqlite3.connect(index)) as source, closing(sqlite3.connect(seeded)) as copy:
            source.backup(copy)
    except (OSError, sqlite3.Error) as exc:
        raise CodegraphUnavailable(f"copying {index}: {exc}") from exc
    # Left untracked, the index would be listed by `git status` and staged by `git add -A`.
    gitops.ignore_locally(worktree, ".codegraph/")
    _codegraph("sync", "--quiet", str(worktree), deadline=deadline)


def _symbols(listing: str) -> list[str]:
    """The symbols a `node --symbols-only` listing names, a method under its class's name as
    `impact` resolves it."""
    names: list[str] = []
    owner = ""
    for name, kind in _SYMBOL_LINE.findall(listing):
        owner = name if kind == "class" else owner
        names.append(f"{owner}.{name}" if kind == "method" and owner else name)
    return list(dict.fromkeys(names))


def _users(listing: str) -> set[str] | None:
    """The files a `node --symbols-only` listing says depend on its file, or None when it names
    only some of them or none in a form this reads."""
    header = listing.partition("\n")[0]
    if header.endswith(_NO_USERS):
        return set()
    found = _USED_BY.search(header)
    if found is None:
        return None
    files = found.group(1).split(", ")
    return None if files[-1].startswith("+") else set(files)


def _dependents(worktree: Path, deadline: float, name: str) -> set[str]:
    """The files holding what uses the symbol `name` directly."""
    out = _codegraph(
        "impact", name, "--depth", "1", "--json", "-p", str(worktree), deadline=deadline
    )
    try:
        found = json.loads(out)
    except ValueError:
        # A name codegraph has not indexed is answered with a line of text and exit code 0.
        return set()
    try:
        return {str(item["filePath"]) for item in found["affected"]}
    except (KeyError, TypeError) as exc:
        raise CodegraphUnavailable(f"codegraph impact {name} printed no affected files") from exc


def _reaches(
    worktree: Path, declared: list[str], held: dict[str, dict[str, str]], deadline: float
) -> list[str]:
    lines: list[str] = []
    with ThreadPoolExecutor() as pool:
        for path in declared:
            # `impact` on a file path answers with that file alone, so the file's dependents
            # come from its `node` listing: a file none of whose dependents is held is skipped.
            listing = _codegraph(
                "node", "-f", path, "--symbols-only", "-p", str(worktree), deadline=deadline
            )
            users = _users(listing)
            if users is not None and not held.keys() & users:
                continue
            names = _symbols(listing)
            found = pool.map(partial(_dependents, worktree, deadline), names)
            for name, files in zip(names, found, strict=True):
                lines += [
                    f"{name} reaches {f} held by {holder} ({key})"
                    for f in sorted(files & held.keys())
                    for holder, key in held[f].items()
                ]
    return lines


def codegraph_lines(
    checkout: Path,
    worktree: Path,
    declared: list[str],
    held: dict[str, dict[str, str]],
    lock: Path,
) -> list[str]:
    """What a claim prints after `codegraph: ` for a worktree of `checkout`: nothing when neither
    the CLI nor an index exists, and one `unavailable` line for any failure, never a raise.
    `declared` and `held` are repository-relative; `held` maps a file to each live holder in the claim's domain and the key it holds;
    `lock` serialises the first claim's `init` of `checkout` across processes."""
    if shutil.which("codegraph") is None and not codegraph_index(checkout).is_file():
        return []
    lines: list[str] = []
    try:
        deadline = time.monotonic() + CODEGRAPH_BUDGET
        _init_once(checkout, lock, deadline)
        _seed_index(checkout, worktree, deadline)
        lines.append(f"ready {worktree}")
        lines += _reaches(worktree, declared, held, deadline)
    except CodegraphUnavailable as exc:
        lines.append(f"unavailable ({exc})")
    return lines
