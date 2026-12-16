"""tm's own state schema as named steps on a frozen baseline.

Each step is one module of `taskmanager.db.state_steps`, `<NNNN>_<slug>.py`, exporting `KIND`,
`apply(conn)` and `LEGACY_VERSION`, and named by its file stem. A database records each step it
applied in `state_steps_applied`, so steps written on separate branches land in any order and a
database applies exactly the ones it lacks."""

import importlib
import pkgutil
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Final, Literal, get_args

from taskmanager.db import state_steps
from taskmanager.db.schema import FROZEN_STATE_VERSION, REGISTRY_SENTINEL
from taskmanager.db.state_steps.baseline import BASELINE_SQL
from taskmanager.db.utils import to_db_timestamp

Kind = Literal["add", "rebuild", "rewrite"]
_STEP_NAME: Final = re.compile(r"(\d{4})_[a-z0-9_]+")
_NOT_STEPS: Final = frozenset({"baseline"})

APPLIED_TABLE_SQL: Final = """CREATE TABLE IF NOT EXISTS state_steps_applied (
    name TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
)"""


class StepModuleError(Exception):
    pass


class RebuildDropsColumn(Exception):
    def __init__(self, table: str, columns: list[str]) -> None:
        super().__init__(
            f"rebuilding {table} would drop {', '.join(columns)}, which the table holds: "
            "add them to the step's body"
        )


@dataclass(frozen=True)
class Step:
    name: str
    kind: Kind
    apply: Callable[[sqlite3.Connection], None]
    # The pre-registry `user_version` that already held this change, for a step converted from
    # a `STATE_MIGRATIONS` entry; None for a step written for the registry.
    legacy_version: int | None

    @property
    def number(self) -> int:
        return int(self.name[:4])


def _load(name: str) -> Step:
    if not _STEP_NAME.fullmatch(name):
        raise StepModuleError(f"state step module {name} is not named <NNNN>_<slug>")
    module = importlib.import_module(f"{state_steps.__name__}.{name}")
    absent = [a for a in ("KIND", "apply", "LEGACY_VERSION") if not hasattr(module, a)]
    if absent:
        raise StepModuleError(f"state step {name} exports no {', '.join(absent)}")
    if module.KIND not in get_args(Kind):
        raise StepModuleError(f"state step {name} has KIND {module.KIND!r}")
    return Step(name, module.KIND, module.apply, module.LEGACY_VERSION)


@cache
def steps() -> tuple[Step, ...]:
    """Every step, in the order they apply: by number, then by name."""
    found = [
        _load(info.name)
        for info in pkgutil.iter_modules(state_steps.__path__)
        if info.name not in _NOT_STEPS
    ]
    return tuple(sorted(found, key=lambda s: (s.number, s.name)))


def number_clashes(found: Sequence[Step]) -> list[str]:
    """One line per `rebuild` or `rewrite` step that shares its number with another step, with
    the `git mv` that moves it past every step. A step numbered at its base's highest plus one
    meets any step that landed at or above that number first, so a shared number is the one sign
    that it would run after a step written later."""
    free = max((s.number for s in found), default=0) + 1
    lines = []
    for step in found:
        others = [o.name for o in found if o.number == step.number and o is not step]
        if step.kind == "add" or not others:
            continue
        here = f"src/taskmanager/db/state_steps/{step.name}"
        moved = f"src/taskmanager/db/state_steps/{free:04d}{step.name[4:]}"
        lines.append(
            f"{step.kind} step {step.name} shares its number with {', '.join(others)}: "
            f"if it is yours, `git mv {here}.py {moved}.py`"
        )
    return lines


def newest_legacy_version() -> int:
    """The highest pre-registry `user_version` this tm migrates from."""
    return max(
        (s.legacy_version for s in steps() if s.legacy_version is not None),
        default=FROZEN_STATE_VERSION,
    )


def run_script(conn: sqlite3.Connection, script: str) -> None:
    """Each statement of `script` in turn on `conn`. Not `executescript`, which commits the open
    transaction first and so drops the write lock a migration holds."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        # `sqlite3_complete()` reads a trigger body's own semicolons as part of it.
        if buf.strip() and sqlite3.complete_statement(buf):
            conn.execute(buf)
            buf = ""
    assert not buf.strip(), f"incomplete statement left over: {buf!r}"


def applied_names(conn: sqlite3.Connection) -> set[str]:
    """The steps the database `conn` reads recorded as applied; none before the registry."""
    held = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'state_steps_applied'"
    ).fetchone()
    if held is None:
        return set()
    return {name for (name,) in conn.execute("SELECT name FROM state_steps_applied")}


def applied_through(conn: sqlite3.Connection, name: str) -> bool:
    """Whether the database holds step `name` and every step that applies before it."""
    known = [s.name for s in steps()]
    if name not in known:
        raise StepModuleError(f"no state step is named {name}")
    done = applied_names(conn)
    return all(n in done for n in known[: known.index(name) + 1])


def missing(conn: sqlite3.Connection) -> list[Step]:
    done = applied_names(conn)
    return [s for s in steps() if s.name not in done]


def unknown(conn: sqlite3.Connection) -> list[str]:
    """Each step the database applied that this tm does not hold, by name."""
    return sorted(applied_names(conn) - {s.name for s in steps()})


def apply(conn: sqlite3.Connection, step: Step) -> None:
    """`step` and its record, on the caller's transaction, so they commit together or not at all."""
    step.apply(conn)
    conn.execute(
        "INSERT INTO state_steps_applied (name, applied_at) VALUES (?, ?)",
        (step.name, to_db_timestamp()),
    )


def create(conn: sqlite3.Connection) -> None:
    """A fresh state database on `conn`: the baseline with every step applied and recorded, at
    `REGISTRY_SENTINEL`. The caller commits."""
    run_script(conn, BASELINE_SQL)
    conn.execute(APPLIED_TABLE_SQL)
    for step in steps():
        apply(conn, step)
    conn.execute(f"PRAGMA user_version = {REGISTRY_SENTINEL}")


def seed(conn: sqlite3.Connection, version: int) -> None:
    """A pre-registry database at the frozen chain's end, from schema `version`, turned into a
    registry one: each step that `version` already held is recorded as applied."""
    conn.execute(APPLIED_TABLE_SQL)
    held = [s.name for s in steps() if s.legacy_version is not None and s.legacy_version <= version]
    applied_at = to_db_timestamp()
    conn.executemany(
        "INSERT INTO state_steps_applied (name, applied_at) VALUES (?, ?)",
        [(name, applied_at) for name in held],
    )
    conn.execute(f"PRAGMA user_version = {REGISTRY_SENTINEL}")


def rebuild_table(
    conn: sqlite3.Connection,
    table: str,
    body_sql: str,
    values: Mapping[str, str] | None = None,
) -> None:
    """`table` rebuilt as `CREATE TABLE "<table>" (<body_sql>)`, every row copied with its
    rowid. `values` maps a column to the SQL expression over the old row that fills it, for a new
    column or one whose stored value changes. Refuses, with nothing changed, a body that lacks a
    column the table holds: a rebuild written before another branch's step added it would drop it.

    Dropping the table drops its indexes and triggers, which the step recreates. Run with foreign
    keys off, as `tm db migrate` runs, or the drop cascades into every table that references it."""
    held = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    staged = f"{table}_rebuilt"
    conn.execute(f'CREATE TABLE "{staged}" ({body_sql})')
    body = [row[1] for row in conn.execute(f'PRAGMA table_info("{staged}")')]
    dropped = [c for c in held if c not in body]
    if dropped:
        conn.execute(f'DROP TABLE "{staged}"')
        raise RebuildDropsColumn(table, dropped)
    fill = {"rowid": "rowid"} | {c: c for c in held} | dict(values or {})
    # rowid first: on a table whose INTEGER PRIMARY KEY aliases it, the key's own value, listed
    # later, is the one stored.
    columns = ["rowid", *(c for c in body if c in fill)]
    conn.execute(
        f'INSERT INTO "{staged}" ({", ".join(columns)}) '
        f'SELECT {", ".join(fill[c] for c in columns)} FROM "{table}"'
    )
    # Keeps the other tables' triggers that name `table` from being re-parsed while it is gone.
    conn.execute("PRAGMA legacy_alter_table = ON")
    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{staged}" RENAME TO "{table}"')
    conn.execute("PRAGMA legacy_alter_table = OFF")
