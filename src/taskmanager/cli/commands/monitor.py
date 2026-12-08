import json
import re
import sys
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.markup import escape

from taskmanager.cli.app import app
from taskmanager.cli.common import _claims, _get_root, _stderr
from taskmanager.engine.claims import Claims
from taskmanager.engine.monitor import Monitor, SystemClock, ledger_changes

_SESSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


# Rows written in the same moment as the first printable one belong in its batch.
_ONCE_SETTLE_SECONDS = 2.0


_ONCE_POLL_SECONDS = 3600.0


_REARM = "re-arm: act on every line above, then run next: in the background"


def _monitor_usage(message: str) -> NoReturn:
    _stderr.print(f"[red]{escape(message)}[/red]")
    raise typer.Exit(code=2)


def _read_monitor_cursor(file: Path) -> tuple[int, list[str] | None, frozenset[str]] | None:
    if not file.is_file():
        return None
    stored = json.loads(file.read_text())
    return int(stored["after"]), stored["specs"], frozenset(stored.get("due", []))


def _write_monitor_cursor(
    file: Path, after: int, specs: list[str] | None, due: frozenset[str] = frozenset()
) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    pending = file.with_suffix(".tmp")
    pending.write_text(json.dumps({"after": after, "specs": specs, "due": sorted(due)}))
    pending.replace(file)


def _emit_batch(lines: list[str], cursor: int, trailer: list[str]) -> None:
    sys.stdout.write("".join(f"{line}\n" for line in [*lines, f"cursor {cursor}", *trailer]))
    sys.stdout.flush()


@app.command("monitor")
def monitor_cmd(
    keepalive: Annotated[
        bool, typer.Option("--keepalive", help="Stream every batch instead of exiting after one")
    ] = False,
    # Accepted for the `next:` lines earlier versions printed, which still re-arm sessions.
    _once: Annotated[bool, typer.Option("--once", hidden=True)] = False,
    after: Annotated[int | None, typer.Option("--after", help="Ledger id to read past")] = None,
    session: Annotated[
        str | None, typer.Option("--session", help="Keeps a cursor and scope")
    ] = None,
    spec: Annotated[list[str] | None, typer.Option("--spec", help="Spec to scope to")] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print the first batch of what happened in the estate past a cursor, and the command that
    continues from it; with `--keepalive`, every batch as it comes."""
    if session is not None and not _SESSION_NAME.match(session):
        _monitor_usage(f"a session name matches {_SESSION_NAME.pattern}, not {session!r}")
    root = _get_root(path)
    file = root / ".taskmanager" / "monitor" / f"{session}.json" if session else None
    try:
        claims = _claims(root)
        newest = _ledger_sequence(claims)
        if after is not None and after > newest:
            _monitor_usage(f"--after {after} is past the ledger's newest id {newest}")
        stored = _read_monitor_cursor(file) if file else None
        specs = spec or (stored[1] if stored else None)
        cursor = after if after is not None else stored[0] if stored else None
        clock = SystemClock()
        monitor = Monitor(
            claims, clock, ledger_changes(claims), stored[2] if stored else frozenset()
        )

        def trailer(found: int) -> list[str]:
            if keepalive:
                return []
            who = f" --session {session}" if session else ""
            return [
                _REARM,
                f"next: tm monitor{who} --after {found}"
                + "".join(f" --spec {s}" for s in specs or []),
            ]

        def settle(found: int, lines: list[str]) -> None:
            _emit_batch(lines, found, trailer(found))
            if file:
                _write_monitor_cursor(file, found, specs, monitor.announced)

        if cursor is None:
            cursor = newest
            sys.stdout.write("start\n")
            _emit_batch([], cursor, trailer(cursor))
            if file:
                _write_monitor_cursor(file, cursor, specs, monitor.announced)
            if not keepalive:
                return
        elif stored is not None:
            sys.stdout.write("start\n")
            sys.stdout.flush()
        while True:
            found = monitor.wait(cursor, specs, session, _ONCE_POLL_SECONDS)
            cursor = found.cursor
            if not found.lines:
                continue
            if not keepalive:
                clock.sleep(_ONCE_SETTLE_SECONDS)
                more = monitor.batch(cursor, specs, session)
                settle(more.cursor, [*found.lines, *more.lines])
                return
            settle(cursor, found.lines)
    except typer.Exit:
        raise
    except Exception as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


def _ledger_sequence(claims: Claims) -> int:
    with claims.ops.ledger_repo.db.get_ledger_connection() as conn:
        row = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'ledger_events'"
        ).fetchone()
    return int(row[0]) if row else 0
