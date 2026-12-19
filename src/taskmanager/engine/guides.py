"""The project guide: one file per role under `.taskmanager/guides`, each write a ledger event."""

import contextlib
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp

GUIDE_NODE = "guide"
ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
# Verbs of the `tm guide` group, so a role of this name could never be addressed as a topic.
RESERVED_ROLES = frozenset({"add", "edit", "remove"})
VERBS = ("add", "edit", "remove")


class GuideError(Exception):
    """A guide write the project guide refuses; the message names the cause."""


@dataclass(frozen=True)
class GuideWrite:
    id: int
    verb: str
    at: datetime
    by: str
    why: str
    text: str | None


def guides_dir(root: Path) -> Path:
    return root / ".taskmanager" / "guides"


def _check_role(role: str) -> None:
    if not ROLE_PATTERN.fullmatch(role):
        raise GuideError(
            f"'{role}' is not a guide role: lowercase letters, digits and '-', first a letter"
        )
    if role in RESERVED_ROLES:
        raise GuideError(f"'{role}' is a tm guide verb, never a role")


def read(root: Path, role: str) -> str | None:
    """The role's file, None when it has none."""
    if not ROLE_PATTERN.fullmatch(role):
        return None
    try:
        return (guides_dir(root) / f"{role}.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def roles(root: Path) -> list[str]:
    """Each role holding a file, sorted."""
    folder = guides_dir(root)
    if not folder.is_dir():
        return []
    return sorted(
        p.stem for p in folder.glob("*.md") if ROLE_PATTERN.fullmatch(p.stem) and p.is_file()
    )


def role_for_key(key: str, taken: Iterable[str] = ()) -> str:
    """The role a section key of the retired `guide` node maps to, free among `taken`."""
    role = re.sub(r"[^a-z0-9-]", "-", key.lower())
    if not role[:1].isalpha() or role in RESERVED_ROLES:
        role = f"topic-{role}"
    held = set(taken)
    candidate, number = role, 1
    while candidate in held:
        number += 1
        candidate = f"{role}-{number}"
    return candidate


def roles_for_keys(keys: Iterable[str]) -> dict[str, str]:
    """Each key's role, assigned in the order given so a clash suffixes the later key."""
    mapped: dict[str, str] = {}
    for key in keys:
        mapped[key] = role_for_key(key, mapped.values())
    return mapped


def write(root: Path, role: str, text: str | None, by: str, why: str, verb: str) -> None:
    """Write the role's file and its event under the state write lock, so two writers of one role
    serialise and no file lands without its event. The event goes straight into audit.db,
    raising on failure: `LedgerRepository.append` writes after the commit and drops a row it
    cannot write."""
    _check_role(role)
    with DatabaseManager(root / ".taskmanager") as db, db.spec_transaction():
        target = guides_dir(root) / f"{role}.md"
        held = target.exists()
        if verb == "add" and held:
            raise GuideError(f"guide '{role}' already has a file: tm guide edit {role}")
        if verb != "add" and not held:
            raise GuideError(f"guide '{role}' has no file: tm guide add {role}")
        tmp = target.with_name(f"{role}.md.tmp")
        try:
            if text is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(text, encoding="utf-8")
            with db.get_ledger_connection() as conn:
                conn.execute(
                    "INSERT INTO ledger_events "
                    "(timestamp, actor_id, command, target_id, payload_json, diff_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        to_db_timestamp(),
                        by,
                        f"guide_{verb}",
                        f"guide:{role}",
                        json.dumps({"role": role, "why": why, "text": text}),
                        json.dumps({}),
                    ),
                )
                conn.commit()
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        if text is None:
            target.unlink()
        else:
            os.replace(tmp, target)


def history(ledger: LedgerRepository) -> dict[str, list[GuideWrite]]:
    """Each role's recorded writes, oldest first."""
    found: dict[str, list[GuideWrite]] = {}
    with ledger.db.get_ledger_connection() as conn:
        rows = conn.execute(
            "SELECT id, timestamp, actor_id, command, payload_json FROM ledger_events "
            "WHERE command IN ('guide_add', 'guide_edit', 'guide_remove') ORDER BY id"
        ).fetchall()
    for row_id, stamp, actor, command, raw in rows:
        payload = json.loads(raw)
        found.setdefault(payload["role"], []).append(
            GuideWrite(
                id=row_id,
                verb=command.removeprefix("guide_"),
                at=parse_db_datetime(stamp),
                by=actor,
                why=payload["why"],
                text=payload["text"],
            )
        )
    return found
