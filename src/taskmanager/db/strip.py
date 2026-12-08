"""The wrapper and the timeout a stored command carried before tm applied `run_wrapper` and its
own limits: state migration 12 and `tm restore` take both out of every `test_command` row and gate
command, and clamp each stored limit to the cap."""

import copy
import math
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, TypeIs

import yaml

from taskmanager.core.shell import quoted_heredoc_bodies

# Seconds: the most a row or a gate may run. Defined below the engine layer, where the migration
# that clamps to it runs; the config model bounds `verify_timeout` and each gate's `timeout` by
# it.
LIMIT_CAP: Final = 600
# Seconds one node's rows may take unless `verify_budget` says otherwise; `verify_timeout` may not
# exceed it, so a stored timeout above it takes the budget along.
VERIFY_BUDGET: Final = 300
# Seconds a test_command verification may run. The clock starts with the command, so a wait
# for a shared runner's slot inside it counts too.
VERIFY_TIMEOUT: Final = 60

# `timeout`, its own flags, and the duration; GNU coreutils' spelling.
_TIMEOUT: Final = re.compile(
    r"(?<!\S)timeout"
    r"(?:\s+(?:--foreground|--preserve-status|--verbose|-v"
    r"|-[sk]\s*\S+|--(?:signal|kill-after)(?:=|\s+)\S+))*"
    r"\s+\d+(?:\.\d+)?[smhd]?(?!\S)\s*"
)
# Seconds per unit of a `timeout` duration.
_UNIT: Final = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_SYSTEMD_RUN: Final = re.compile(r"(?<!\S)systemd-run(?!\S)")
# One shell word, its quoted parts included, so a quoted option value is never split.
_WORD: Final = re.compile(r"""(?:[^\s'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+""")
# The options of `systemd-run --help` (systemd 259) that take a value: as the next word, unless
# a long one carries it after `=` or a short one inside its own word.
_SHORT_VALUED: Final = frozenset("CHMEpu")
_LONG_VALUED: Final = frozenset(
    {
        "background", "capsule", "description", "expand-environment", "gid", "host", "job-mode",
        "json", "machine", "nice", "on-active", "on-boot", "on-calendar", "on-startup",
        "on-unit-active", "on-unit-inactive", "path-property", "property", "root-directory",
        "service-type", "setenv", "slice", "socket-property", "timer-property", "uid", "unit",
        "working-directory",
    }
)  # fmt: skip


def _takes_next(option: str) -> bool:
    """Whether `option`, a word that starts with `-`, leaves its value to the next word."""
    if option.startswith("--"):
        return "=" not in option and option[2:] in _LONG_VALUED
    letters = option[1:]
    for at, letter in enumerate(letters):
        if letter in _SHORT_VALUED:
            return at == len(letters) - 1
    return False


def _wrapper_spans(command: str) -> Iterator[tuple[int, int]]:
    """Each `systemd-run` with every option getopt would read as its own, up to the first word
    that is not one, or through `--`."""
    for run in _SYSTEMD_RUN.finditer(command):
        end, value_next = run.end(), False
        for word in _WORD.finditer(command, run.end()):
            text = word.group()
            if not value_next and (text == "-" or not text.startswith("-")):
                break
            end = word.end()
            if text == "--" and not value_next:
                break
            value_next = not value_next and _takes_next(text)
        while end < len(command) and command[end].isspace():
            end += 1
        yield run.start(), end


def strip_command(command: str) -> tuple[str, list[str]]:
    """`command` without any `timeout` or `systemd-run` sequence, and the sequences taken out in
    the order they sat in it. A sequence that starts inside a quoted heredoc's body is program
    text, so it stays."""
    bodies = quoted_heredoc_bodies(command)
    found = sorted(
        (start, end)
        for start, end in [
            *((m.start(), m.end()) for m in _TIMEOUT.finditer(command)),
            *_wrapper_spans(command),
        ]
        if not any(first <= start < last for first, last in bodies)
    )
    if not found:
        return command, []
    kept, removed, at = [], [], 0
    for start, end in found:
        if start < at:
            continue
        kept.append(command[at:start])
        removed.append(command[start:end].strip())
        at = end
    kept.append(command[at:])
    return "".join(kept).rstrip(), removed


# (name, command), or (name, command, prefix) for a row whose command is also its label: once
# stripped, it is named by the prefix and the label it then holds.
type Row = tuple[str, str] | tuple[str, str, str]


@dataclass
class Rewrite:
    # Each row's command as stripped, or None where it held nothing to strip; in the given order.
    rows: list[str | None]
    # The config as rewritten; None when it was given none or held nothing to rewrite.
    document: dict[str, Any] | None
    lines: list[str]
    # Each `systemd-run` sequence taken out, in order: with no document to hold it, the caller
    # records the first as `run_wrapper`.
    wrappers: list[str]
    # (row name, seconds) for each row whose stripped sequences held a `timeout`, its largest; in
    # row order, each named as it stands once stripped. With no document to raise
    # `verify_timeout`, the caller passes them on.
    timeouts: list[tuple[str, int]] = field(default_factory=list)


def _seconds(sequence: str) -> int:
    """The seconds of a removed `timeout …` sequence: its last word is the duration, so an option's
    value never counts."""
    duration = sequence.split()[-1]
    number = duration.rstrip("smhd")
    return math.ceil(Fraction(number) * _UNIT[duration[len(number) :]])


def _is_int(value: Any) -> TypeIs[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _removed(name: str, removed: list[str]) -> str:
    return f"{name}: removed {', '.join(f'`{r}`' for r in removed)}"


def _gates(config: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each gate the nested `config` stores, as its dotted key and its mapping."""
    repos = config.get("repos")
    for repo, entry in repos.items() if isinstance(repos, dict) else ():
        gates = entry.get("gates") if isinstance(entry, dict) else None
        for name, gate in gates.items() if isinstance(gates, dict) else ():
            if isinstance(gate, dict):
                yield f"repos.{repo}.gates.{name}", gate


def test_command_row(node_id: str, label: str, pattern: str | None) -> Row:
    """A stored `test_command` row as `rewrite_stored` reads it. Its command is `pattern`, or its
    label when that is empty, as the runner reads it; such a row is relabelled by the strip, so it
    carries the prefix its name puts before the label."""
    prefix = f"{node_id} test_command "
    return (prefix + label, pattern) if pattern else (prefix + label, label, prefix)


def rewrite_stored(
    rows: Sequence[Row],
    document: Mapping[str, Any] | None = None,
    wrappers: Sequence[str] = (),
    timeouts: Sequence[tuple[str, int]] = (),
) -> Rewrite:
    """Each `(name, command)` row and the gate commands of the nested config `document` with
    their wrappers and timeouts taken out, `verify_timeout` and each gate's `timeout` clamped to
    `LIMIT_CAP`, `verify_timeout` raised to the largest row timeout of `timeouts`, taken out
    elsewhere, and of those taken out here, within the cap and a stored `verify_budget`,
    `verify_budget`, while unset, set to a `verify_timeout` above its default, and `run_wrapper`,
    while unset, set to the first `systemd-run` sequence of `wrappers`, taken out elsewhere, and
    then of those taken out here. Each row whose timeout stays above `verify_timeout` is named.
    Idempotent: what it wrote holds nothing it takes out."""
    lines: list[str] = []
    found: list[str] = []
    row_timeouts: list[tuple[str, int]] = []

    def strip(name: str, command: str) -> tuple[str, list[str]]:
        new, removed = strip_command(command)
        if removed:
            lines.append(_removed(name, removed))
            found.extend(r for r in removed if _SYSTEMD_RUN.match(r))
        return new, removed

    def strip_row(name: str, command: str, *labelled: str) -> str | None:
        new, removed = strip(name, command)
        seconds = [_seconds(r) for r in removed if _TIMEOUT.match(r)]
        if seconds:
            row_timeouts.append((f"{labelled[0]}{new}" if labelled else name, max(seconds)))
        return new if removed else None

    stripped = [strip_row(*row) for row in rows]
    if document is None:
        return Rewrite(stripped, None, lines, found, row_timeouts)
    config = copy.deepcopy(dict(document))
    before = len(lines)
    for key, gate in _gates(config):
        command = gate.get("command")
        new, removed = strip(f"{key}.command", command) if isinstance(command, str) else ("", [])
        if removed:
            gate["command"] = new
        if _over_cap(gate.get("timeout")):
            lines.append(f"{key}.timeout: {gate['timeout']} -> {LIMIT_CAP}")
            gate["timeout"] = LIMIT_CAP
    if _over_cap(config.get("verify_timeout")):
        lines.append(f"verify_timeout: {config['verify_timeout']} -> {LIMIT_CAP}")
        config["verify_timeout"] = LIMIT_CAP
    limit = config.get("verify_timeout", VERIFY_TIMEOUT)
    ran = [*timeouts, *row_timeouts]
    above: list[str] = []
    # A limit that is not a number is left for the config model to refuse.
    if ran and _is_int(limit):
        budget = config.get("verify_budget")
        largest = min(
            max(seconds for _, seconds in ran), LIMIT_CAP, *([budget] if _is_int(budget) else [])
        )
        if largest > limit:
            limit = config["verify_timeout"] = largest
            lines.append(f"verify_timeout: set to {limit}, the largest timeout taken out of a row")
        above = [
            f"{name}: its timeout of {seconds} s is above verify_timeout {limit}"
            for name, seconds in ran
            if seconds > limit
        ]
    timeout = config.get("verify_timeout")
    if _is_int(timeout) and timeout > VERIFY_BUDGET and "verify_budget" not in config:
        lines.append(f"verify_budget: set to {timeout}")
        config["verify_budget"] = timeout
    first = [*wrappers, *found]
    if first and not config.get("run_wrapper"):
        config["run_wrapper"] = first[0]
        lines.append(f"run_wrapper: set to `{first[0]}`")
    changed = len(lines) > before
    return Rewrite(stripped, config if changed else None, [*lines, *above], found, row_timeouts)


def _over_cap(value: Any) -> bool:
    return _is_int(value) and value > LIMIT_CAP


def write_document(path: Path, document: Mapping[str, Any]) -> None:
    # Renamed over the file, so a reader never meets it half written.
    staged = path.with_name(f"{path.name}.tmp")
    staged.write_text(yaml.safe_dump(dict(document), sort_keys=True), encoding="utf-8")
    os.replace(staged, path)


def _test_commands(conn: sqlite3.Connection) -> list[tuple[int, str, Row]]:
    """Each stored `test_command` as (id, the column holding its command, its row)."""
    return [
        (
            row_id,
            "expected_pattern" if pattern else "target_path",
            test_command_row(node_id, label, pattern),
        )
        for row_id, node_id, label, pattern in conn.execute(
            "SELECT id, node_id, target_path, expected_pattern FROM node_verifications "
            "WHERE verification_type = 'test_command' ORDER BY id"
        )
    ]


def strip_rows(conn: sqlite3.Connection) -> Rewrite:
    """Rewrites every stored `test_command` row on `conn` as `rewrite_stored` does, with one
    line per row it changed. A row that strips to another row of its node is that row, so it is
    deleted, and its timeout is named by the row it duplicates. The config is the caller's: it is written under its store's lock once the
    transaction holding these rows is about to commit."""
    stored = _test_commands(conn)
    done = rewrite_stored([row for _, _, row in stored])
    for (row_id, column, (name, *_)), command in zip(stored, done.rows, strict=True):
        if command is None:
            continue
        updated = conn.execute(
            f"UPDATE OR IGNORE node_verifications SET {column} = ? WHERE id = ?",
            (command, row_id),
        )
        if updated.rowcount == 0:
            conn.execute("DELETE FROM node_verifications WHERE id = ?", (row_id,))
            done.lines.append(f"{name}: deleted, the same row as another once stripped")
    return done


def migration_12(conn: sqlite3.Connection) -> Rewrite:
    """State schema 12, run on `state.db` and on `archive.db`, which shares its schema.
    `tm db migrate` rewrites `config.yaml` with the wrappers it returns."""
    return strip_rows(conn)
