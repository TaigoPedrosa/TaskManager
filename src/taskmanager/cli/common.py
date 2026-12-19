import ipaddress
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from dishka import Container, make_container
from rich import print
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typer._click.globals import get_current_context

from taskmanager.core.durations import duration
from taskmanager.core.enums import LedgerCommand, NodeKind
from taskmanager.core.models import Job, LedgerEvent, Node
from taskmanager.core.status import DisplayStatus, Merge, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.archive import archive_due
from taskmanager.engine.claims import Claims, UnknownHarness, require_harness
from taskmanager.engine.config import ConfigError, ConfigStore
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.operations import OperationError, Operations
from taskmanager.engine.search import SearchError
from taskmanager.engine.snapshot import DisplayView, display_view, phase_of, stored_status
from taskmanager.renderers.importers import REFUSED, BulkImporter, Imported

# Soft wrap: a refusal is one line a script can match, whatever the terminal width.
_stderr = Console(stderr=True, soft_wrap=True)


def _emit(data: Any, as_yaml: bool = False) -> None:
    """Raw to stdout: `rich.print` wraps long lines inside strings and the output stops parsing.

    YAML carries the same document in fewer tokens, which is what an agent reading it pays for.
    """
    if as_yaml:
        import yaml

        class _Dumper(yaml.SafeDumper):  # type: ignore[misc]
            pass

        def _text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
            style = "|" if "\n" in value else None
            return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)

        _Dumper.add_representer(str, _text)
        sys.stdout.write(
            yaml.dump(
                json.loads(json.dumps(data, default=str)),
                Dumper=_Dumper,
                sort_keys=False,
                allow_unicode=True,
                width=10_000,
            )
        )
        return
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


# A restore reads only exports carrying one of these markers; an export without one came from a
# pre-lifecycle tm, whose statuses and gated edges this version does not store. Versions 1 and 2
# store `merge: main`, which restore reads as `spec`. Versions 1 to 3 carry no `on_target`, so a
# restored node is on its target only at the DONE it states, a LANDED one moved to DONE included.
# Versions 1 to 4 carry no `completed_at`, so a restored finished node counts as completed at its
# restore. Versions 1 to 5 predate tiers, so a Claude id in their model lists or `models.*` is
# read as its tier. Versions 1 to 6 carry no `investigations` or `resume_at`, so a restored node
# has had no investigation and has none due. Versions 1 to 7 carry no `landings`, so a restored
# node has no landing record. Versions 1 to 8 name the end state COMPLETED, which a restore reads
# as DONE.
EXPORT_FORMAT: dict[str, Any] = {"format": "tm-lifecycle", "version": 10}


# Config keys whose value holds only on the machine that set it: an export leaves them out, and
# a restore keeps the restoring machine's own.
MACHINE_LOCAL_KEYS = frozenset({"worktree_dir"})


def _node_row(node: Node, state: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": node.id,
        "kind": node.kind.value,
        "title": node.title,
        "status": node.status.value,
        "state": state or node.status.value,
        "priority": node.priority,
        "target_repo": node.target_repo,
        "acceptable_models": node.acceptable_models,
    }
    if node.kind != NodeKind.DECISION:
        # A decision has no cycle: it is never claimed, reviewed, fixed or landed.
        row |= {
            "phase": phase_of(node),
            "review": node.review,
            "fix": node.fix,
            "merge": node.merge.value,
        }
    return row


def _view(container: Container) -> DisplayView:
    return display_view(container.get(NodeRepository))


def _list_rows(
    container: Container,
    kind: NodeKind,
    status: Status | None,
    state: DisplayStatus | None = None,
    node_repo: NodeRepository | None = None,
) -> list[dict[str, Any]]:
    node_repo = node_repo or container.get(NodeRepository)
    view = display_view(node_repo)
    nodes = [
        n for n in node_repo.list_nodes(kind=kind) if status is None or stored_status(n) == status
    ]
    rows = [_node_row(n, view.display(n)) for n in nodes]
    return [r for r in rows if state is None or r["state"] == state]


_STATE_OPTION = typer.Option(
    "--state", help="Filter by derived state (BLOCKED_BY_TASK, STALE, WAITING_REVIEW, ...)"
)


def _text_input(inline: str | None, file: Path | None, inline_name: str, file_name: str) -> str:
    """Text given inline or from a file, never both and never neither."""
    if inline is not None and file is not None:
        raise typer.BadParameter(f"give {inline_name} or {file_name}, not both")
    if file is not None:
        return file.read_text(encoding="utf-8")
    if inline is None:
        raise typer.BadParameter(f"give {inline_name} or {file_name}")
    return inline


@contextmanager
def _refusing() -> Iterator[None]:
    """A refusal is its message and exit 1, never a traceback."""
    try:
        yield
    except OperationError as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


_PRE_LIFECYCLE = (
    "this directory holds a pre-lifecycle estate: the owner moves it with `tm init --archive` to "
    "`.taskmanager/archive-<timestamp>/` and re-imports the ongoing work; stop and report"
)


def _refuse_pre_lifecycle(root: Path) -> None:
    # Checked before any connection opens: opening one on an old estate raises mid-command.
    with DatabaseManager(root / ".taskmanager") as db:
        held = db.is_pre_lifecycle()
    if held:
        _stderr.print(f"[red]{escape(_PRE_LIFECYCLE)}[/red]")
        raise typer.Exit(code=1)


def _close_on_exit(close: Callable[[], None]) -> None:
    """Runs `close` when the command returns, in its own process or under `CliRunner`."""
    ctx = get_current_context(silent=True)
    if ctx is not None:
        ctx.call_on_close(close)


def _claims(root: Path, agent: str | None = None) -> Claims:
    """Claims wired to the landing engine, which a merge claim starts its job through; the
    ledger names `agent` as the actor of every event they record, `cli` without one."""
    _refuse_pre_lifecycle(root)
    claims = MergeJobs.open(root, actor=agent).claims
    _close_on_exit(claims.close)
    return claims


def _find_root(start: Path) -> Path | None:
    for candidate in (start, *start.parents):
        if (candidate / ".taskmanager").is_dir():
            return candidate
    return None


def _get_root(path: Path | None, *, must_exist: bool = True) -> Path:
    """`-C`, then `$TM_ROOT`, then the nearest ancestor holding a `.taskmanager`, then the same
    search from the repository a worktree was cut from (a worktree can live outside the root).

    A root with no database is an error, never a fresh empty one: opening it used to create a
    `.taskmanager` wherever the command happened to run, and every claim made in it was invisible.
    """
    if path is not None:
        root = path.resolve()
    elif os.environ.get("TM_ROOT"):
        root = Path(os.environ["TM_ROOT"]).resolve()
    else:
        cwd = Path.cwd().resolve()
        found = _find_root(cwd)
        if found is None:
            try:
                res = subprocess.run(
                    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                common = res.stdout.strip() if res.returncode == 0 else ""
            except OSError:
                # No git on PATH: `tm doctor` still runs to say so.
                common = ""
            if common:
                found = _find_root(Path(common).resolve().parent)
        root = found if found is not None else cwd
    if must_exist and not (root / ".taskmanager").is_dir():
        raise typer.BadParameter(
            f"no .taskmanager at {root}: pass -C or set TM_ROOT; the owner runs `tm init` there"
        )
    return root


@contextmanager
def _user_errors() -> Iterator[None]:
    """A bad configuration or a failing provider is one line and exit 1, never a traceback."""
    try:
        yield
    except (ConfigError, SearchError) as exc:
        sys.stderr.write(f"{exc}\n")
        raise typer.Exit(code=1) from exc


def _get_container(path: Path | None) -> Container:
    root = _get_root(path, must_exist=False)
    _refuse_pre_lifecycle(root)
    # Opened once here so a state.db at any schema but this tm's refuses every command, even one
    # that only reads audit.db or cache.db.
    with DatabaseManager(root / ".taskmanager") as db, db.get_state_connection():
        pass
    container = make_container(TaskManagerProvider(root))
    _close_on_exit(container.close)
    return container


def _record_ledger(
    container: Container,
    command: LedgerCommand | str,
    target_id: str | None = None,
    actor_id: str = "cli",
    payload: dict[str, Any] | None = None,
    diff: dict[str, Any] | None = None,
) -> None:
    container.get(LedgerRepository).append(
        LedgerEvent(
            actor_id=actor_id,
            command=command,
            target_id=target_id,
            payload=payload or {},
            diff=diff or {},
        )
    )


def _resolve_task_id(runtime_repo: RuntimeRepository, task_id: str | None) -> str:
    if task_id:
        return task_id

    cwd = Path.cwd().resolve()
    for lease in runtime_repo.list_leases():
        if lease.worktree_path:
            wt = Path(lease.worktree_path).resolve()
            if cwd == wt or wt in cwd.parents:
                return lease.task_id

    try:
        res = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True,
            text=True,
            check=False,
        )
        branch = res.stdout.strip()
        if branch.startswith("tm/"):
            return branch[len("tm/") :]
    except (subprocess.SubprocessError, OSError) as exc:
        logging.getLogger(__name__).debug("Failed to resolve task from branch: %s", exc)

    raise typer.BadParameter(
        "task_id is required or current working directory must be within a task worktree"
    )


def _print_rows(title: str, rows: list[dict[str, Any]]) -> None:
    table = Table(title=title)
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("State", style="yellow")
    table.add_column("Priority", justify="right")
    for r in rows:
        table.add_row(escape(r["id"]), escape(r["title"]), r["state"], str(r["priority"]))
    print(table)


_JSON_OPTION = typer.Option("--json", help="Output as JSON")


_YAML_OPTION = typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")


def _print_container(
    label: str,
    container: Container,
    node_id: str,
    children_label: str,
    as_json: bool = False,
    as_yaml: bool = False,
) -> None:
    node_repo = container.get(NodeRepository)
    node = node_repo.get_node(node_id)
    if node is None:
        _stderr.print(f"[red]{label} '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    view = _view(container)
    children = node_repo.get_children(node_id)
    with _refusing():
        state = view.display(node)
    if as_json or as_yaml:
        _emit(_node_row(node, state) | {"children": children}, as_yaml)
        return
    print(f"[bold cyan]{label}:[/] {node.id}")
    print(f"[bold]Title:[/] {escape(node.title)}")
    print(f"[bold]Status:[/] {node.status.value}")
    print(f"[bold]State:[/] {state}")
    print(f"[bold]Priority:[/] {node.priority}")
    if children:
        print(f"[bold]{children_label}:[/] {escape(', '.join(children))}")


# A plain string, not a choice of the enum, so a refused value reaches `parse_merge` and its
# message.
_MERGE_OPTION = typer.Option(
    "--merge",
    metavar="|".join(Merge),
    help="Land on the parent's branch, or where the spec lands",
)


def _csv(raw: str | None) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def _known_harness(claims: Claims, harness: str | None) -> None:
    try:
        require_harness(harness or claims.config.harness, claims.config)
    except UnknownHarness as exc:
        raise typer.BadParameter(str(exc), param_hint="--harness") from exc


_AgentOption = Annotated[
    str | None, typer.Option("--agent", help="Refused unless the node's live lease is this agent's")
]


_TokenOption = Annotated[
    str | None, typer.Option("--token", help="Refused unless the node's live lease is this claim's")
]


def _dotted_get(doc: dict[str, Any], dotted: str) -> tuple[bool, Any]:
    """(True, value) once the top-level name is a real field; a nested name a run's `result` never
    populated is a known field with nothing there, not an unknown one, so it resolves to None."""
    head, _, rest = dotted.partition(".")
    if head not in doc:
        return False, None
    cur: Any = doc[head]
    for part in rest.split(".") if rest else []:
        if not isinstance(cur, dict) or part not in cur:
            return True, None
        cur = cur[part]
    return True, cur


def _pick_fields(doc: dict[str, Any], fields: str) -> dict[str, Any]:
    requested = [f.strip() for f in fields.split(",") if f.strip()]
    picked: dict[str, Any] = {}
    unknown = []
    for f in requested:
        found, value = _dotted_get(doc, f)
        if found:
            picked[f] = value
        else:
            unknown.append(f)
    if unknown:
        valid = ", ".join(sorted(doc))
        _stderr.print(f"[red]unknown field(s): {', '.join(unknown)} (valid: {valid})[/red]")
        raise typer.Exit(code=1)
    return picked


def _print_jobs(title: str, jobs: list[Job]) -> None:
    table = Table(title=title)
    columns = (
        "Job ID",
        "Kind",
        "Node ID",
        "Repo",
        "Target",
        "State",
        "Step",
        "Started",
        "Active",
        "Gate",
        "Lock",
        "Parked",
        "Heartbeat",
    )
    for column in columns:
        table.add_column(column)
    now = datetime.now(tz=UTC)
    for job in jobs:
        table.add_row(
            escape(job.id),
            job.kind.value,
            escape(job.node_id),
            escape(job.repo),
            escape(job.target),
            job.state.value,
            escape(job.step or "-"),
            job.started_at.isoformat() if job.started_at else "",
            duration(job.active_seconds(now)),
            duration(job.gate_seconds()),
            duration(job.lock_seconds()),
            duration(job.parked_seconds(now)),
            job.heartbeat.isoformat(),
        )
    print(table)


def _archive_due(root: Path) -> None:
    def warn(spec_id: str, exc: Exception) -> None:
        sys.stderr.write(f"warning: spec {spec_id} was not archived: {type(exc).__name__}\n")

    archive_due(root, datetime.now(tz=UTC), warn)


def _refuse_import(source: str, reason: str) -> NoReturn:
    _stderr.print(f"[red]{escape(f'{REFUSED}{source}: {reason.removeprefix(REFUSED)}')}[/red]")
    raise typer.Exit(code=1)


class _RefusingImporter:
    """A refused import prints why and exits 1 instead of a traceback."""

    def __init__(self, importer: BulkImporter, source: str) -> None:
        self._importer = importer
        self._source = source

    def import_dict(
        self,
        data: Any,
        *,
        move: bool = False,
        dry_run: bool = False,
        strict: bool = False,
    ) -> Imported:
        if not isinstance(data, dict):
            _refuse_import(self._source, "the document is not a mapping")
        try:
            return self._importer.import_dict(data, move=move, dry_run=dry_run, strict=strict)
        except ValueError as exc:
            _refuse_import(self._source, str(exc))
        except (KeyError, TypeError, AttributeError) as exc:
            _refuse_import(self._source, f"malformed document ({type(exc).__name__}: {exc})")

    def restore(self, documents: Sequence[Any]) -> None:
        try:
            self._importer.restore(documents)
        except ValueError as exc:
            _refuse_import(self._source, str(exc))
        except (KeyError, TypeError, AttributeError) as exc:
            _refuse_import(self._source, f"malformed document ({type(exc).__name__}: {exc})")


def _config_store(root: Path) -> ConfigStore:
    """The store `tm config` writes through: moving a default branch is checked against every
    branch cut from it."""
    return ConfigStore(
        root,
        lambda before, after: (
            _get_container(root).get(Operations).check_default_branches(before, after)
        ),
    )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _web_record(root: Path) -> Path:
    return root / ".taskmanager" / "web.json"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_start(pid: int) -> str | None:
    # Field 22 of /proc/<pid>/stat is the start tick; it tells a reused pid from the server.
    # The comm field may hold spaces, so the split starts after its closing parenthesis.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return stat.rpartition(")")[2].split()[19]


def _read_web_record(root: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(_web_record(root).read_text())
    except OSError, ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
        return None
    return record


def _live_web_record(root: Path) -> dict[str, Any] | None:
    record = _read_web_record(root)
    if record is None or not _pid_alive(record["pid"]):
        return None
    started = record.get("started")
    if started is not None and _process_start(record["pid"]) not in (None, started):
        return None
    return record
