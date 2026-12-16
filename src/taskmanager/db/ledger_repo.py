import json
import logging
import sqlite3
from collections.abc import Collection, Iterable
from datetime import datetime
from typing import Any

from taskmanager.core.models import LedgerEvent
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp


class LedgerRepository:
    def __init__(self, db_mgr: DatabaseManager) -> None:
        self.db = db_mgr

    def append(self, event: LedgerEvent) -> None:
        self.db.after_commit(lambda: self._write(event))

    def _write(self, event: LedgerEvent) -> None:
        # The ledger records a write that has already committed, so failing here would report
        # that write as failed and drop every entry queued after this one.
        try:
            self._insert(event)
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("ledger entry %s lost: %s", event.command, exc)

    def _insert(self, event: LedgerEvent) -> None:
        now_str = to_db_timestamp(event.timestamp)
        with self.db.get_ledger_connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO ledger_events (
                    timestamp, actor_id, command, target_id, payload_json, diff_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    now_str,
                    event.actor_id,
                    event.command,
                    event.target_id,
                    json.dumps(event.payload),
                    json.dumps(event.diff),
                ),
            )
            conn.commit()
            if event.id is None and cursor.lastrowid is not None:
                event.id = cursor.lastrowid

    def list_events(self, target_id: str | None = None, limit: int = 50) -> list[LedgerEvent]:
        with self.db.get_ledger_connection() as conn:
            if target_id is not None:
                rows = conn.execute(
                    """
                    SELECT id, timestamp, actor_id, command, target_id, payload_json, diff_json
                    FROM ledger_events
                    WHERE target_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (target_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, timestamp, actor_id, command, target_id, payload_json, diff_json
                    FROM ledger_events
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [_row_to_event(r) for r in rows]

    def after(self, cursor: int) -> list[LedgerEvent]:
        """Every event with an id past `cursor`, oldest first."""
        with self.db.get_ledger_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, timestamp, actor_id, command, target_id, payload_json, diff_json
                FROM ledger_events WHERE id > ? ORDER BY id
                """,
                (cursor,),
            ).fetchall()
        return [_row_to_event(r) for r in rows]

    def newest_at(self, cursor: int, window: int = 1000) -> datetime | None:
        """The latest timestamp among the `window` events up to `cursor`; None when there are
        none. Compared as datetimes, since the stored text drops a zero fraction."""
        with self.db.get_ledger_connection() as conn:
            rows = conn.execute(
                "SELECT timestamp FROM ledger_events WHERE id <= ? ORDER BY id DESC LIMIT ?",
                (cursor, window),
            ).fetchall()
        return max((parse_db_datetime(r[0]) for r in rows), default=None)

    def events_of(self, target_ids: Iterable[str]) -> dict[str, list[LedgerEvent]]:
        """Each of `target_ids`' events, oldest first."""
        ids = list(target_ids)
        with self.db.get_ledger_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT id, timestamp, actor_id, command, target_id, payload_json, diff_json
                FROM ledger_events
                WHERE target_id IN ({",".join("?" for _ in ids)})
                ORDER BY id
                """,
                ids,
            ).fetchall()
        events: dict[str, list[LedgerEvent]] = {}
        for r in rows:
            events.setdefault(r[4], []).append(_row_to_event(r))
        return events

    def events_about(self, node_ids: Iterable[str]) -> dict[str, list[LedgerEvent]]:
        """Each node's events, oldest first, those aimed at one of its sections (`<node>:<key>`)
        included."""
        about: dict[str, list[LedgerEvent]] = {}
        with self.db.get_ledger_connection() as conn:
            for node_id in node_ids:
                prefix = f"{node_id}:"
                rows = conn.execute(
                    """
                    SELECT id, timestamp, actor_id, command, target_id, payload_json, diff_json
                    FROM ledger_events
                    WHERE target_id = ? OR substr(target_id, 1, ?) = ?
                    ORDER BY id
                    """,
                    (node_id, len(prefix), prefix),
                ).fetchall()
                about[node_id] = [_row_to_event(r) for r in rows]
        return about

    def last_command_at(self, command: str) -> dict[str, datetime]:
        """When the ledger last recorded `command` against each target that has one."""
        with self.db.get_ledger_connection() as conn:
            rows = conn.execute(
                "SELECT target_id, MAX(timestamp) FROM ledger_events "
                "WHERE command = ? AND target_id IS NOT NULL GROUP BY target_id",
                [command],
            ).fetchall()
        return {r[0]: parse_db_datetime(r[1]) for r in rows}

    def completed_at(
        self, target_ids: Iterable[str], statuses: Collection[str] = ("DONE",)
    ) -> dict[str, datetime]:
        """When the ledger last recorded each of `target_ids` moving to one of `statuses`."""
        ids = list(target_ids)
        if not ids:
            return {}
        statuses = list(statuses)
        placeholders = ",".join("?" for _ in ids)
        moved_to = ",".join("?" for _ in statuses)
        with self.db.get_ledger_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT target_id, timestamp FROM ledger_events WHERE id IN (
                    SELECT MAX(id) FROM ledger_events
                    WHERE target_id IN ({placeholders})
                    AND json_extract(payload_json, '$.to') IN ({moved_to})
                    GROUP BY target_id
                )
                """,
                [*ids, *statuses],
            ).fetchall()
        return {r[0]: parse_db_datetime(r[1]) for r in rows}


def _row_to_event(r: Any) -> LedgerEvent:
    return LedgerEvent(
        id=r[0],
        timestamp=parse_db_datetime(r[1]),
        actor_id=r[2],
        command=r[3],
        target_id=r[4],
        payload=json.loads(r[5]),
        diff=json.loads(r[6]),
    )
