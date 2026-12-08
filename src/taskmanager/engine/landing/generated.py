"""Rebuilds the generated files a merge conflict is made of, so no agent merges them by hand."""

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Literal

from taskmanager.engine import gates


def _git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(worktree), *args], capture_output=True, text=True, check=False
    )


def _commands(paths: Sequence[str], generated: Mapping[str, str]) -> list[str] | None:
    """The distinct commands whose globs cover `paths`, in config order; None when a path
    matches no glob."""
    found: dict[str, None] = {}
    for path in paths:
        hits = [cmd for glob, cmd in generated.items() if PurePosixPath(path).full_match(glob)]
        if not hits:
            return None
        found.update(dict.fromkeys(hits))
    return list(found)


def rebuild(
    worktree: Path,
    generated: Mapping[str, str],
    side: Literal["ours", "theirs"],
    timeout: int,
    wrapper: Sequence[str],
    log: Path,
) -> bool:
    """Finishes the merge in progress in `worktree` when every conflicted path matches a glob of
    `generated`: takes the target's `side` of each, runs each matching command there, stages the
    conflicted paths and commits. False leaves the merge as the conflict left it.

    `side` is `ours` where the worktree sits on the target and `theirs` where it sits on the
    landing and the target is what merges in."""
    listed = _git(worktree, "diff", "--name-only", "--diff-filter=U", "-z")
    paths = [p for p in listed.stdout.split("\0") if p]
    commands = _commands(paths, generated) if paths else None
    if commands is None:
        return False
    # Restoring the conflict needs the unmerged index entries, so nothing is staged until every
    # command has passed.
    ok = _git(worktree, "checkout", f"--{side}", "--", *paths).returncode == 0
    for command in commands if ok else ():
        run = gates.run_gate(
            command, worktree, timeout, None, log=log, label=f"generated {command}", wrapper=wrapper
        )
        if run.exit_code != 0:
            ok = False
            break
    if not ok:
        _git(worktree, "checkout", "-m", "--", *paths)
        return False
    staged = _git(worktree, "add", "--sparse", "--", *paths)
    committed = _git(worktree, "commit", "--no-edit", "--no-verify")
    return staged.returncode == 0 and committed.returncode == 0
