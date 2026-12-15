"""The row rule: a `test_command` runs only the tests its task touched, single-process, inside
the limits tm applies. One pure function of a command and its task's declared files."""

import fnmatch
import re
import shlex
from collections.abc import Collection, Sequence
from typing import Final, NamedTuple

from taskmanager.core.enums import VerificationType
from taskmanager.core.lockscope import declared_paths
from taskmanager.core.shell import quoted_heredoc_bodies
from taskmanager.core.status import EXITS, Status
from taskmanager.db.graph_reader import GraphData
from taskmanager.db.node_repo import node_keys

_MKTEMP: Final = "$(mktemp -d)"
_SUBSTITUTION: Final = re.compile(r"\$\([^)]*\)?")
_DURATION: Final = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_SEPARATORS: Final = frozenset({"&&", "||", ";", "|", "&"})
_TEST_DIRS: Final = frozenset({"tests", "test"})
_TEST_NAMES: Final = ("test_*", "*_test.*", "*.test.*")
_GLOB: Final = re.compile(r"[*?\[]")
_PYTEST_FLAGS: Final = ("-n", "--numprocesses", "--dist")
_CONCURRENCY: Final = "--test-concurrency"
# `timeout`'s own flags may sit between it and the duration.
_TIMEOUT_REACH: Final = 4
_TIMEOUT_VALUED: Final = frozenset({"-k", "-s", "--kill-after", "--signal"})


class RowBreak(NamedTuple):
    rule: str
    token: str


def broken_rule(command: str, declared_files: Collection[str]) -> RowBreak | None:
    """The first rule `command` breaks, with the token that breaks it; None when it keeps all.
    A quoted heredoc's body that no shell reads is text, so no rule reads it."""
    command = _shell_text(command)
    for found in _SUBSTITUTION.finditer(command):
        if found.group() != _MKTEMP:
            return RowBreak("holds a command substitution other than $(mktemp -d)", found.group())
    if "`" in command:
        return RowBreak("holds a command substitution other than $(mktemp -d)", "`")
    if "systemd-run" in command:
        return RowBreak("wraps itself in systemd-run", "systemd-run")
    tokens = _tokens(command.replace(_MKTEMP, "$d"))
    timed = _timeout(tokens)
    if timed is not None:
        return RowBreak("sets its own timeout", timed)
    parallel = _parallel(tokens)
    if parallel is not None:
        return RowBreak("runs tests in parallel", parallel)
    return _test_paths(tokens, frozenset(_normal(f) for f in declared_files))


def row_refusal(label: str, command: str, declared_files: Collection[str]) -> str | None:
    """The refusal text for a row named `label`, or None when it keeps the rule."""
    found = broken_rule(command, declared_files)
    return None if found is None else f"row rule: {label}: {found.rule}: {found.token}"


def refused_rows(data: GraphData) -> list[str]:
    """One line per refused `test_command` row of each node still open, ordered by node id and
    then row id. The command is the one the runner runs: `expected_pattern or target_path`."""
    lines: list[str] = []
    for node_id in sorted(data.nodes):
        node = data.nodes[node_id]
        if node.status == Status.COMPLETED or node.status in EXITS:
            continue
        verifications = data.verifications.get(node_id, [])
        declared = declared_paths(node_keys(node, verifications))
        rows = sorted(
            (v for v in verifications if v.verification_type == VerificationType.TEST_COMMAND),
            key=lambda v: v.id or 0,
        )
        for v in rows:
            refusal = row_refusal(v.target_path, v.expected_pattern or v.target_path, declared)
            if refusal is not None:
                lines.append(f"{node_id}: {refusal}")
    return lines


def _shell_text(command: str) -> str:
    kept, at = [], 0
    for start, end in quoted_heredoc_bodies(command):
        kept.append(command[at:start])
        at = end
    kept.append(command[at:])
    return "".join(kept)


def _tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        return command.split()


def _segments(tokens: Sequence[str]) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _SEPARATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return segments


def _timeout(tokens: Sequence[str]) -> str | None:
    for i, token in enumerate(tokens):
        if token != "timeout":
            continue
        rest = iter(tokens[i + 1 : i + 1 + _TIMEOUT_REACH])
        for follower in rest:
            if follower in _TIMEOUT_VALUED:
                next(rest, None)
            elif _DURATION.fullmatch(follower):
                return f"timeout {follower}"
    return None


def _runner_args(segment: Sequence[str]) -> tuple[bool, Sequence[str]]:
    """Whether `segment` runs pytest (True) or `node --test` (False), and the words after it;
    an empty tuple of arguments when it runs neither."""
    for i, token in enumerate(segment):
        if token.rsplit("/", 1)[-1] == "pytest":
            return True, segment[i + 1 :]
        if token == "--test" and i > 0 and segment[i - 1].rsplit("/", 1)[-1] == "node":
            return False, segment[i + 1 :]
    return True, ()


def _parallel(tokens: Sequence[str]) -> str | None:
    for segment in _segments(tokens):
        is_pytest, args = _runner_args(segment)
        for i, arg in enumerate(args):
            if is_pytest and (
                arg in _PYTEST_FLAGS
                or (arg.startswith("-n") and not arg.startswith("--"))
                or arg.startswith(("--numprocesses=", "--dist="))
            ):
                return arg
            if not is_pytest and arg.startswith(_CONCURRENCY):
                value = arg.partition("=")[2] or (args[i + 1] if i + 1 < len(args) else "")
                if not value.isdigit() or int(value) > 1:
                    return arg
    return None


def _normal(path: str) -> str:
    return path.removeprefix("./")


def _parts(token: str) -> list[str]:
    return [part for part in _normal(token).split("/") if part]


def _names_tests(token: str) -> bool:
    if token.startswith("-") or "$" in token or ("/" not in token and "." not in token):
        return False
    parts = _parts(token)
    if not parts:
        return False
    return bool(_TEST_DIRS & set(parts)) or any(fnmatch.fnmatch(parts[-1], p) for p in _TEST_NAMES)


def _is_directory(token: str) -> bool:
    parts = _parts(token)
    return token.endswith("/") or "." not in parts[-1] or parts[-1] in _TEST_DIRS


def _test_paths(tokens: Sequence[str], declared: frozenset[str]) -> RowBreak | None:
    for segment in _segments(tokens):
        selected = "-k" in segment
        for token in segment:
            path, named, _ = token.partition("::")
            if not _names_tests(path):
                continue
            if _GLOB.search(path) or _is_directory(path):
                return RowBreak("names a directory or glob of test paths", token)
            if not (named or selected) and _normal(path) not in declared:
                return RowBreak("names a test path outside its task's declared_files", token)
    return None
