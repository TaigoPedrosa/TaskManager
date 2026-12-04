"""The wrapper and the timeout a stored command carried before tm applied `run_wrapper` and its
own limits: state migration 12 and `tm restore` take both out of every `test_command` row and gate
command, and clamp each stored limit to the cap."""

import copy
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

# Seconds: the most a row or a gate may run. Defined below the engine layer, where the migration
# that clamps to it runs; the config model bounds `verify_timeout` and each gate's `timeout` by
# it.
LIMIT_CAP: Final = 600
# Seconds one node's rows may take unless `verify_budget` says otherwise; `verify_timeout` may not
# exceed it, so a stored timeout above it takes the budget along.
VERIFY_BUDGET: Final = 300

# `timeout`, its own flags, and the duration; GNU coreutils' spelling.
_TIMEOUT: Final = re.compile(
    r"(?<!\S)timeout"
    r"(?:\s+(?:--foreground|--preserve-status|--verbose|-v"
    r"|-[sk]\s*\S+|--(?:signal|kill-after)(?:=|\s+)\S+))*"
    r"\s+\d+(?:\.\d+)?[smhd]?(?!\S)\s*"
)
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
    the order they sat in it."""
    found = sorted(
        [*((m.start(), m.end()) for m in _TIMEOUT.finditer(command)), *_wrapper_spans(command)]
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


def rewrite_stored(
    rows: Sequence[tuple[str, str]],
    document: Mapping[str, Any] | None = None,
    wrappers: Sequence[str] = (),
) -> Rewrite:
    """Each `(name, command)` row and the gate commands of the nested config `document` with
    their wrappers and timeouts taken out, `verify_timeout` and each gate's `timeout` clamped to
    `LIMIT_CAP`, `verify_budget`, while unset, set to a `verify_timeout` above its default, and `run_wrapper`,
    while unset, set to the first `systemd-run` sequence of `wrappers`, taken out elsewhere, and then of those taken out here. Idempotent: what it wrote
    holds nothing it takes out."""
    lines: list[str] = []
    found: list[str] = []

    def strip(name: str, command: str) -> str | None:
        new, removed = strip_command(command)
        if not removed:
            return None
        lines.append(_removed(name, removed))
        found.extend(r for r in removed if _SYSTEMD_RUN.match(r))
        return new

    stripped = [strip(name, command) for name, command in rows]
    if document is None:
        return Rewrite(stripped, None, lines, found)
    config = copy.deepcopy(dict(document))
    before = len(lines)
    for key, gate in _gates(config):
        command = gate.get("command")
        if isinstance(command, str) and (new := strip(f"{key}.command", command)) is not None:
            gate["command"] = new
        if _over_cap(gate.get("timeout")):
            lines.append(f"{key}.timeout: {gate['timeout']} -> {LIMIT_CAP}")
            gate["timeout"] = LIMIT_CAP
    if _over_cap(config.get("verify_timeout")):
        lines.append(f"verify_timeout: {config['verify_timeout']} -> {LIMIT_CAP}")
        config["verify_timeout"] = LIMIT_CAP
    timeout = config.get("verify_timeout")
    if (
        isinstance(timeout, int)
        and not isinstance(timeout, bool)
        and timeout > VERIFY_BUDGET
        and "verify_budget" not in config
    ):
        lines.append(f"verify_budget: set to {timeout}")
        config["verify_budget"] = timeout
    first = [*wrappers, *found]
    if first and not config.get("run_wrapper"):
        config["run_wrapper"] = first[0]
        lines.append(f"run_wrapper: set to `{first[0]}`")
    return Rewrite(stripped, config if len(lines) > before else None, lines, found)


def _over_cap(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > LIMIT_CAP


def write_document(path: Path, document: Mapping[str, Any]) -> None:
    # Renamed over the file, so a reader never meets it half written.
    staged = path.with_name(f"{path.name}.tmp")
    staged.write_text(yaml.safe_dump(dict(document), sort_keys=True), encoding="utf-8")
    os.replace(staged, path)


def _test_commands(conn: sqlite3.Connection) -> list[tuple[int, str, str, str]]:
    """Each stored `test_command` as (id, name, the column holding its command, the command): the
    command is `expected_pattern`, or `target_path` when that is empty, as the runner reads it."""
    return [
        (
            row_id,
            f"{node_id} test_command {label}",
            "expected_pattern" if pattern else "target_path",
            pattern or label,
        )
        for row_id, node_id, label, pattern in conn.execute(
            "SELECT id, node_id, target_path, expected_pattern FROM node_verifications "
            "WHERE verification_type = 'test_command' ORDER BY id"
        )
    ]


def strip_rows(conn: sqlite3.Connection) -> Rewrite:
    """Rewrites every stored `test_command` row on `conn` as `rewrite_stored` does, with one
    line per row it changed. A row that strips to another row of its node is that row, so it is
    deleted. The config is the caller's: it is written under its store's lock once the
    transaction holding these rows is about to commit."""
    stored = _test_commands(conn)
    done = rewrite_stored([(name, command) for _, name, _, command in stored])
    for (row_id, name, column, _), command in zip(stored, done.rows, strict=True):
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
