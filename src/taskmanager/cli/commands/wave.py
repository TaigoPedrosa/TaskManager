import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from taskmanager.cli.app import wave_app
from taskmanager.cli.common import _claims, _get_container, _get_root, _known_harness
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.discovery import discover, djb2

_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_CYCLE_IDS = re.compile(r"(?<=; wait cycle [0-9a-f]{12}): .*$")


def _run_id(run: str | None) -> str | None:
    if run is not None and _RUN_RE.fullmatch(run) is None:
        raise typer.BadParameter(
            f"{run!r} must start with a letter or digit and hold only letters, digits, '.', "
            "'_' and '-'"
        )
    return run


def _retired_width(flag: str, key: str) -> Callable[[int | None], None]:
    """Refuses `flag` while the command line is parsed, before any store opens. One plain line,
    not a `BadParameter`, whose usage box would put `Usage:` first in a caller's captured log."""

    def refuse(value: int | None) -> None:
        if value is not None:
            sys.stderr.write(f"{flag} is no longer read: run tm config set {key} {value}\n")
            raise typer.Exit(2)

    return refuse


@wave_app.command("discover")
def wave_discover(
    session: Annotated[str, typer.Option("--session", help="Dispatching session id")],
    _slots: Annotated[
        int | None,
        typer.Option("--slots", hidden=True, callback=_retired_width("--slots", "dispatch.slots")),
    ] = None,
    _max_strong: Annotated[
        int | None,
        typer.Option(
            "--max-strong",
            hidden=True,
            callback=_retired_width("--max-strong", "dispatch.max_strong"),
        ),
    ] = None,
    spec: Annotated[
        list[str] | None,
        typer.Option("--spec", help="Spec id to search, repeatable; omitted means every node"),
    ] = None,
    exclude: Annotated[
        list[str] | None, typer.Option("--exclude", help="Node id to never choose this run")
    ] = None,
    hold_merge: Annotated[
        list[str] | None,
        typer.Option("--hold-merge", help="Node id whose merge is not offered, repeatable"),
    ] = None,
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--only", help="Node id to choose among, repeatable; omitted means every node"
        ),
    ] = None,
    reserve: Annotated[
        str | None,
        typer.Option(
            "--reserve",
            metavar="RUN",
            callback=_run_id,
            help="Hold each chosen id for this session until its claim, or 600 s, so no other "
            "discovery chooses it; RUN's earlier reservations are replaced",
        ),
    ] = None,
    reserve_limit: Annotated[
        int | None,
        typer.Option(
            "--reserve-limit",
            min=1,
            help="Choose, and so reserve, at most this many nodes: a run passes its batch",
        ),
    ] = None,
    harness: Annotated[
        str | None,
        typer.Option("--harness", help="Resolve each model for this harness (default: config)"),
    ] = None,
    lines: Annotated[
        bool,
        typer.Option(
            "--lines",
            help="Quote-free lines instead of JSON: `N id action model kind repos requires`, "
            "`H <held>`, `W <waiting>`; an empty list prints `-`",
        ),
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """One dispatch wave's batch: a JSON payload line, then `__CHECK n=<chosen> h=<djb2>`.

    A caller with no shell of its own (a Workflow script) echoes the two lines back verbatim;
    the checksum lets the caller reject a transcription that is not byte-exact. `--lines` exists
    for a small-model runner, which drops keys when it retypes nested JSON into a string field.
    """
    claims = _claims(_get_root(path), agent=session)
    _known_harness(claims, harness)
    payload, chosen_count = discover(
        claims,
        spec or None,
        session,
        claims.config.dispatch.slots,
        claims.config.dispatch.max_strong,
        exclude,
        hold_merge,
        reserve,
        harness,
        reserve_limit,
        only,
        max_standard=claims.config.dispatch.max_standard,
        max_light=claims.config.dispatch.max_light,
    )
    if not lines:
        sys.stdout.write(f"{payload}\n__CHECK n={chosen_count} h={djb2(payload)}\n")
        return
    data = json.loads(payload)

    def flat(values: list[str] | None) -> str:
        return ",".join(values or []) or "-"

    out = [
        f"N {n['id']} {n['action']} {n['model'] or '-'} {n['kind']} "
        f"{flat(n.get('repos'))} {flat(n.get('requires'))}"
        for n in data["chosen"]
    ]
    # A held reason can quote free text, such as a condition's --needs, and the caller reads one
    # record per line.
    # and a cycle's ids stay in the payload: the line the caller checksums carries its hash only.
    out += [f"H {_CYCLE_IDS.sub('', ' '.join(held.split()))}" for held in data.get("held", [])]
    out.append(f"W {data.get('waiting_for_slot', 0)}")
    sys.stdout.write("\n".join(out) + "\n")


@wave_app.command("unreserve")
def wave_unreserve(
    node_ids: Annotated[list[str], typer.Argument(help="Node ids this session will not claim")],
    session: Annotated[str, typer.Option("--session", help="Session the reservations name")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Free the ids a `tm wave discover --reserve` of this session chose but will not claim."""
    _get_container(_get_root(path)).get(RuntimeRepository).unreserve_own(session, node_ids)
