import dataclasses
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, NoReturn, cast
from urllib.parse import quote, urlsplit

import typer
from dishka import Container, make_container
from rich import print
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from taskmanager import __version__
from taskmanager.core.enums import (
    ImportFormat,
    LedgerCommand,
    NodeKind,
    RecommendationStrategy,
    RelationType,
    RenderView,
    SearchMode,
    TransferMode,
    VerificationType,
)
from taskmanager.core.lifecycle import advance, next_action
from taskmanager.core.models import Condition, Job, Lease, LedgerEvent, Node, backup_of
from taskmanager.core.naming import QualifiedPath
from taskmanager.core.status import (
    IN_STEP,
    Action,
    ConditionStage,
    DecisionStatus,
    DisplayStatus,
    Event,
    FindingState,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Severity,
    Status,
)
from taskmanager.db.connection import (
    DatabaseManager,
    JobsRunning,
    StateNotInitialized,
    StateSchemaTooNew,
    StateSchemaTooOld,
)
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.db.schema import STATE_SCHEMA_VERSION, node_models_as_tiers
from taskmanager.db.strip import rewrite_stored, strip_rows
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine import doctor, harnesses, setup
from taskmanager.engine.archive import (
    ARCHIVE_FILE,
    archive_due,
    archive_path,
    archive_spec,
    archived_repo,
    completion_times,
    merge_archive,
    refuse_clashing_archive,
    unarchive_spec,
)
from taskmanager.engine.chains import landing_chain
from taskmanager.engine.claims import (
    LIVE_JOBS,
    Blocker,
    Claims,
    DecisionSpec,
    UnknownHarness,
    require_harness,
)
from taskmanager.engine.config import TIERS, ConfigError, ConfigStore
from taskmanager.engine.decisions import DECISION_STATUS_LABELS, read_decision
from taskmanager.engine.discovery import discover, djb2
from taskmanager.engine.heuristics import RecommendationEngine
from taskmanager.engine.landing import Landing
from taskmanager.engine.monitor import Clock, Monitor, SystemClock, ledger_changes
from taskmanager.engine.operations import GUIDE_NODE, OperationError, Operations
from taskmanager.engine.search import SearchEngine, SearchError
from taskmanager.engine.shape import cross_plan_edges, spec_shapes
from taskmanager.engine.snapshot import (
    DisplayView,
    SnapshotBuilder,
    apply_cycle,
    cycle_of,
    display_view,
    phase_of,
    stored_status,
    waits_on,
)
from taskmanager.engine.verification import result_line
from taskmanager.renderers.importers import REFUSED, BulkImporter, Imported
from taskmanager.renderers.markdown import MarkdownRenderer

app = typer.Typer(
    name="taskmanager",
    help="Local agentic task tracker system powered by SQLite and DAG heuristics",
    context_settings={"help_option_names": ["-h", "--help"]},
)
spec_app = typer.Typer(name="spec", help="Manage specifications")
plan_app = typer.Typer(name="plan", help="Manage plans")
task_app = typer.Typer(name="task", help="Manage tasks")
section_app = typer.Typer(name="section", help="Manage node sections")
run_app = typer.Typer(name="run", help="Execution coordination and leases")
wave_app = typer.Typer(name="wave", help="Batch-choosing for a dispatch wave")
verify_app = typer.Typer(name="verify", help="Machine checks of a task's deliverable")
audit_app = typer.Typer(name="audit", help="Audit ledger event logs")
web_app = typer.Typer(name="web", help="Interactive web visualizer and exporter")
config_app = typer.Typer(name="config", help="Project configuration (.taskmanager/config.yaml)")
finding_app = typer.Typer(name="finding", help="A review's findings and the answers to them")
check_app = typer.Typer(
    name="check", help="The deletions an implement or fix ran, an optional record"
)
note_app = typer.Typer(name="note", help="One-line notes an implement or fix leaves")
decision_app = typer.Typer(name="decision", help="Raise and answer decisions")
job_app = typer.Typer(name="job", help="Landing and sync jobs")
land_app = typer.Typer(name="land", help="Start a node's landing")
condition_app = typer.Typer(name="condition", help="States outside the corpus a node waits on")
db_app = typer.Typer(name="db", help="The estate's state.db schema")
harness_app = typer.Typer(name="harness", help="The agent CLIs tm routes steps to")

# Soft wrap: a refusal is one line a script can match, whatever the terminal width.
_stderr = Console(stderr=True, soft_wrap=True)

app.add_typer(spec_app)
app.add_typer(plan_app)
app.add_typer(task_app)
app.add_typer(section_app)
app.add_typer(run_app)
app.add_typer(wave_app)
app.add_typer(verify_app)
app.add_typer(audit_app)
app.add_typer(web_app)
app.add_typer(config_app)
app.add_typer(finding_app)
app.add_typer(check_app)
app.add_typer(note_app)
app.add_typer(decision_app)
app.add_typer(job_app)
app.add_typer(land_app)
app.add_typer(db_app)
app.add_typer(harness_app)
task_app.add_typer(condition_app)


def _print_version(value: bool) -> None:
    if value:
        sys.stdout.write(f"tm {__version__}\n")
        raise typer.Exit


@app.callback()
def main_callback(
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Print tm's version and exit",
        ),
    ] = False,
) -> None:
    pass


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
# restored node is on its target only at the LANDED or COMPLETED it states. Versions 1 to 4 carry
# no `completed_at`, so a restored COMPLETED node counts as completed at its restore. Versions 1 to
# 5 predate tiers, so a Claude id in their model lists or `models.*` is read as its tier. Versions
# 1 to 6 carry no `investigations` or `resume_at`, so a restored node has had no investigation
# and has none due.
EXPORT_FORMAT: dict[str, Any] = {"format": "tm-lifecycle", "version": 7}
EXPORT_FORMATS_MERGE_MAIN = (
    {"format": "tm-lifecycle", "version": 1},
    {"format": "tm-lifecycle", "version": 2},
)
EXPORT_FORMATS_CLAUDE_IDS = (
    *EXPORT_FORMATS_MERGE_MAIN,
    {"format": "tm-lifecycle", "version": 3},
    {"format": "tm-lifecycle", "version": 4},
    {"format": "tm-lifecycle", "version": 5},
)
READABLE_EXPORT_FORMATS = (
    *EXPORT_FORMATS_CLAUDE_IDS,
    {"format": "tm-lifecycle", "version": 6},
    EXPORT_FORMAT,
)
# Config keys whose value holds only on the machine that set it: an export leaves them out, and
# a restore keeps the restoring machine's own.
MACHINE_LOCAL_KEYS = frozenset({"worktree_dir"})


def _task_spec_id(node_repo: NodeRepository, task_id: str) -> str | None:
    """The spec that owns a task, walking up through any number of nested plans, or None when
    no ancestor is a spec -- what `--spec none` filters for."""
    return node_repo.get_ancestor_of_kind(task_id, NodeKind.SPEC)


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


def _next_action(container: Container, node: Node) -> str | None:
    """The step a claim of this node would take, before claimability is asked.

    A landing stopped for an agent is handed over by a merge claim, so a `MERGING` node whose
    landing job waits for one reads `merge`; every other step in progress reads null.
    """
    status = stored_status(node)
    if not isinstance(status, Status):
        return None
    if status == Status.MERGING:
        jobs = container.get(JobRepository).for_node(node.id)
        waiting = any(j.kind == JobKind.LAND and j.state == JobState.NEEDS_AGENT for j in jobs)
        return Action.MERGE.value if waiting else None
    action = next_action(container.get(SnapshotBuilder).cycle(node))
    return action.value if action is not None else None


@contextmanager
def _refusing() -> Iterator[None]:
    """A refusal is its message and exit 1, never a traceback."""
    try:
        yield
    except OperationError as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


_PRE_LIFECYCLE = (
    "this directory holds a pre-lifecycle estate: run `tm init --archive` to move it to "
    "`.taskmanager/archive-<timestamp>/` and start fresh, then re-import the ongoing work"
)


def _refuse_pre_lifecycle(root: Path) -> None:
    # Checked before any connection opens: opening one on an old estate raises mid-command.
    if DatabaseManager(root / ".taskmanager").is_pre_lifecycle():
        _stderr.print(f"[red]{escape(_PRE_LIFECYCLE)}[/red]")
        raise typer.Exit(code=1)


def _claims(root: Path, agent: str | None = None) -> Claims:
    """Claims wired to the landing engine, which a merge claim starts its job through; the
    ledger names `agent` as the actor of every event they record, `cli` without one."""
    _refuse_pre_lifecycle(root)
    return Landing.open(root, actor=agent).claims


def _landing(root: Path, agent: str | None = None) -> Landing:
    _refuse_pre_lifecycle(root)
    return Landing.open(root, actor=agent)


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
            f"no .taskmanager at {root}: pass -C, set TM_ROOT, or run `tm init` there"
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
    with DatabaseManager(root / ".taskmanager").get_state_connection():
        pass
    return make_container(TaskManagerProvider(root))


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


@app.command("init")
def init(
    archive: Annotated[
        bool,
        typer.Option(
            "--archive",
            help="Move a pre-lifecycle estate to .taskmanager/archive-<timestamp>/ first",
        ),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Take every found value and ask nothing")
    ] = False,
    repos: Annotated[
        list[str] | None,
        typer.Option("--repo", metavar="<repo>", help="A repository in repo_order, repeatable"),
    ] = None,
    gates: Annotated[
        list[str] | None,
        typer.Option(
            "--gate", metavar="<repo>=<command>", help="A repository's main gate, repeatable"
        ),
    ] = None,
    worktree_dir: Annotated[
        str | None, typer.Option("--worktree-dir", metavar="<dir>", help="Set worktree_dir")
    ] = None,
    name: Annotated[
        str | None,
        typer.Option(
            "--name", metavar="<name>", help="The name tm web shows; the folder's unless set"
        ),
    ] = None,
    track_estate: Annotated[
        bool | None,
        typer.Option(
            "--track-estate/--ignore-estate",
            help="Keep .taskmanager/ tracked for sharing, or ignore it in .gitignore",
        ),
    ] = None,
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Target project root directory")
    ] = None,
) -> None:
    """Create the estate under .taskmanager, walk the project's configuration at a terminal (each
    step not already set), and print what tm needs, with the command that fixes each missing piece."""
    root = _get_root(path, must_exist=False)
    flags = setup.Flags(
        repos=repos or [],
        gates=dict(_gate_flag(g) for g in gates or []),
        worktree_dir=worktree_dir,
        name=name,
        track_estate=track_estate,
    )
    if archive:
        try:
            moved = DatabaseManager.archive_pre_lifecycle(root)
        except ValueError as exc:
            _stderr.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=1) from exc
        print(f"[yellow]Moved the pre-lifecycle estate to {moved}[/yellow]")
    container = _get_container(root)
    db = container.get(DatabaseManager)
    db.init_all()
    _record_ledger(container, command=LedgerCommand.INIT, target_id=str(root))
    print(f"[green]Initialized .taskmanager in {root}[/green]")
    try:
        with _user_errors(), _refusing():
            setup.configure(root, _config_store(root), flags, _init_ask(yes))
    finally:
        _exclude_local_state(root)
    sys.stdout.writelines(f"{fact.line()}\n" for fact in _doctor_facts(root))
    sys.stdout.write(
        "next: read `tm guide overview`, then give every repository a task lands in a main gate: "
        'tm config set repos.<repo>.gates.main.command "<command>"\n'
    )


def _gate_flag(raw: str) -> tuple[str, str]:
    repo, sep, command = raw.partition("=")
    if not sep or not repo or not command.strip():
        raise typer.BadParameter(f"'{raw}' is not <repo>=<command>", param_hint="--gate")
    return repo, command


def _stdin_is_terminal() -> bool:
    return sys.stdin.isatty()


def _init_ask(yes: bool) -> setup.Ask | None:
    if yes:
        return lambda _question, found: found
    if not _stdin_is_terminal():
        return None
    return lambda question, found: str(
        typer.prompt(question, default=found, show_default=bool(found))
    )


def _exclude_local_state(root: Path) -> None:
    """When the root sits in a git repository, its estate and worktrees go in .git/info/exclude:
    they are this machine's state, and `git status` would otherwise list them as untracked."""
    try:
        res = subprocess.run(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-path",
                "info/exclude",
            ],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return
    lines = res.stdout.splitlines()
    if res.returncode != 0 or len(lines) != 2:
        return
    toplevel, exclude = Path(lines[0]), Path(lines[1])
    with _user_errors():
        worktrees = ConfigStore(root).resolve("worktree_dir").value
    patterns = []
    for local in (root / ".taskmanager", (root / worktrees).resolve()):
        if local.is_relative_to(toplevel):
            patterns.append(f"/{local.relative_to(toplevel).as_posix()}/")
    text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    missing = [p for p in patterns if p not in text.splitlines()]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lead = "\n" if text and not text.endswith("\n") else ""
        exclude.write_text(text + lead + "".join(f"{p}\n" for p in missing), encoding="utf-8")


def _doctor_facts(root: Path) -> list[doctor.Fact]:
    with _user_errors():
        return doctor.facts(root)


@app.command("doctor")
def doctor_cmd(
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """What tm needs and what helps it, each missing piece with the command that fixes it, then
    the worktree leftovers with their sizes, none deleted; exit 1 only when a required piece is
    missing."""
    root = _get_root(path, must_exist=False)
    found = _doctor_facts(root)
    with _user_errors():
        report = doctor.worktree_report(root)
    if yaml_output:
        _emit(
            {
                "facts": [dataclasses.asdict(f) for f in found],
                "worktrees": None if report is None else report.as_dict(),
            },
            as_yaml=True,
        )
    else:
        sys.stdout.writelines(f"{fact.line()}\n" for fact in found)
        if report is not None:
            sys.stdout.writelines(f"{line}\n" for line in report.lines())
    raise typer.Exit(code=doctor.exit_code(found))


@harness_app.command("list")
def harness_list(
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Each harness, whether its CLI is on PATH, and the model each tier runs on."""
    with _user_errors():
        config = ConfigStore(_get_root(path, must_exist=False)).project()
    for name, cli, *tiers in harnesses.rows(config):
        mapped = "; ".join(f"{tier}={model}" for tier, model in zip(TIERS, tiers, strict=True))
        sys.stdout.write(f"{name}: cli {cli}; {mapped}\n")


@harness_app.command("models")
def harness_models(name: str) -> None:
    """The models a harness's own CLI offers, with the config line that maps a tier."""
    try:
        harness = harnesses.known(name)
        if harness.no_listing:
            sys.stdout.write(f"{harness.no_listing}\n")
            return
        listed = harnesses.models(harness)
    except harnesses.HarnessError as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    sys.stdout.writelines(f"{model}\n" for model in listed)
    sys.stdout.write(f"next: tm config set harnesses.{name}.models.<tier> <model>\n")


@spec_app.command("add")
def spec_add(
    title: str,
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Specification slug/id")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority (1-100)")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    review: Annotated[
        bool, typer.Option("--review/--no-review", help="A review step follows the children")
    ] = True,
    fix: Annotated[
        bool, typer.Option("--fix/--no-fix", help="A rejection is fixed on this node")
    ] = True,
    land_on: Annotated[
        str | None,
        typer.Option(
            "--land-on",
            metavar="<branch>",
            help="The branch the spec lands on (default: repos.<repo>.default_branch)",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a spec, the top-level node that lands on its own branch."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    with _refusing():
        spec_id = ops.add_spec(
            title, slug, priority, order, review=review, fix=fix, land_on=land_on
        )
    print(f"[green]Added spec {spec_id}[/green]")


def _print_rows(title: str, rows: list[dict[str, Any]]) -> None:
    table = Table(title=title)
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("State", style="yellow")
    table.add_column("Priority", justify="right")
    for r in rows:
        table.add_row(escape(r["id"]), escape(r["title"]), r["state"], str(r["priority"]))
    print(table)


@spec_app.command("list")
def spec_list(
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    archived: Annotated[
        bool, typer.Option("--archived", help="List the archived specs instead")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List specs with their derived state."""
    root = _get_root(path)
    rows = _list_rows(
        _get_container(root),
        NodeKind.SPEC,
        status,
        state,
        archived_repo(root) if archived else None,
    )
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    _print_rows("Specifications", rows)


@spec_app.command("archive")
def spec_archive(
    spec_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move a finished spec and its whole subtree and history out of the hot databases."""
    root = _get_root(path)
    _get_container(root)
    with _refusing():
        archive_spec(root, spec_id)
    print(f"[green]Archived spec {escape(spec_id)}[/green]")


@spec_app.command("unarchive")
def spec_unarchive(
    spec_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Move an archived spec back into the hot databases."""
    root = _get_root(path)
    _get_container(root)
    with _refusing():
        unarchive_spec(root, spec_id)
    print(f"[green]Unarchived spec {escape(spec_id)}[/green]")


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


@spec_app.command("get")
def spec_get(
    spec_id: str,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one spec and its plans."""
    container = _get_container(_get_root(path))
    _print_container("Spec", container, spec_id, "Plans", json_output, yaml_output)


# A plain string, not a choice of the enum, so a refused value reaches `parse_merge` and its
# message.
_MERGE_OPTION = typer.Option(
    "--merge",
    metavar="|".join(Merge),
    help="Land on the parent's branch, or where the spec lands",
)


@plan_app.command("move")
def plan_move(
    plan_id: str,
    spec: Annotated[str, typer.Option("--spec", help="New parent spec ID")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Re-parent a plan and its tasks under a spec that lands on the same branch."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        ops.move_plan(plan_id, spec)
    print(f"[green]Moved {plan_id} to {spec}[/green]")


@plan_app.command("add")
def plan_add(
    title: str,
    spec: Annotated[str, typer.Option("--spec", help="Parent spec ID")],
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Plan slug")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    review: Annotated[
        bool | None,
        typer.Option("--review/--no-review", help="A review step follows the children"),
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed on this plan")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a plan under a spec."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    with _refusing():
        plan_id = ops.add_plan(
            title, spec, slug, priority, order, review=review, fix=fix, merge=merge
        )
    print(f"[green]Added plan {plan_id}[/green]")


@plan_app.command("list")
def plan_list(
    spec: Annotated[str | None, typer.Option("--spec", help="Filter by spec ID")] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List plans, optionally those of one spec."""
    container = _get_container(_get_root(path))
    rows = _list_rows(container, NodeKind.PLAN, status, state)
    if spec:
        children = set(container.get(NodeRepository).get_children(spec))
        rows = [r for r in rows if r["id"] in children]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    _print_rows("Plans", rows)


@plan_app.command("get")
def plan_get(
    plan_id: str,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one plan and its tasks."""
    container = _get_container(_get_root(path))
    _print_container("Plan", container, plan_id, "Tasks", json_output, yaml_output)


def _csv(raw: str | None) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


_SET_OPTION = typer.Option(
    "--set",
    help="Frontmatter key=value, repeatable; the value is JSON when it parses "
    '(declared_files=\'["a","b"]\'), else text',
)


_ADD_FIELD_OPTIONS: dict[str, str] = {
    "target_repo": "--repo",
    "title": "the TITLE argument",
    "priority": "--priority",
    "ordinal": "--order",
    "acceptable_models": "--models",
    "review": "--review/--no-review",
    "fix": "--fix/--no-fix",
    "merge": "--merge",
    "requires": "--requires",
}

_UPDATE_FIELD_OPTIONS: dict[str, str] = {
    "target_repo": "--repo",
    "title": "--title",
    "priority": "--priority",
    "acceptable_models": "--models",
    "review": "--review/--no-review",
    "fix": "--fix/--no-fix",
    "merge": "--merge",
    "requires": "--requires",
    "land_order": "--land-order",
}


def _frontmatter_pairs(pairs: list[str] | None, options: dict[str, str]) -> dict[str, Any]:
    frontmatter: dict[str, Any] = {}
    for pair in pairs or []:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise typer.BadParameter(f"--set takes key=value, got '{pair}'")
        if key in Node.model_fields:
            # A frontmatter key named like a field is stored beside the field and never read.
            if key in options:
                how = f"set it with {options[key]}"
            elif key in _ADD_FIELD_OPTIONS or key in _UPDATE_FIELD_OPTIONS:
                how = "this command has no option for it"
            else:
                how = "tm sets it"
            raise typer.BadParameter(f"{key} is a node field, not frontmatter: {how}")
        try:
            frontmatter[key] = json.loads(raw)
        except ValueError:
            frontmatter[key] = raw
    return frontmatter


@task_app.command("add")
def task_add(
    title: str,
    plan: Annotated[str, typer.Option("--plan", help="Parent plan ID")],
    slug: Annotated[str | None, typer.Option("--slug", "-s", help="Task slug")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p", help="Priority")] = 50,
    order: Annotated[int, typer.Option("--order", "-o", help="Display order")] = 0,
    depends_on: Annotated[
        str | None, typer.Option("--depends-on", help="Comma-separated dependency IDs")
    ] = None,
    models: Annotated[
        str | None, typer.Option("--models", help="Comma-separated acceptable models")
    ] = None,
    review: Annotated[
        bool | None,
        typer.Option("--review/--no-review", help="A review step follows implement"),
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed by this task")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    requires: Annotated[
        str | None, typer.Option("--requires", help="Comma-separated agent capabilities")
    ] = None,
    repo: Annotated[str | None, typer.Option("--repo", help="Target repository directory")] = None,
    set_frontmatter: Annotated[list[str] | None, _SET_OPTION] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create a task under a plan."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    frontmatter = _frontmatter_pairs(set_frontmatter, _ADD_FIELD_OPTIONS)
    with _refusing():
        task_id = ops.add_task(
            title,
            plan,
            slug,
            priority,
            order,
            _csv(depends_on),
            _csv(models),
            review=review,
            fix=fix,
            merge=merge,
            requires=_csv(requires),
            frontmatter=frontmatter,
            repo=repo,
        )
    print(f"[green]Added task {task_id}[/green]")


@task_app.command("supersede")
def task_supersede(
    old_id: str,
    new_id: str,
    transfer_blocks: Annotated[
        str,
        typer.Option(
            "--transfer-blocks", help="Transfer blocks: all, none, or comma-separated task IDs"
        ),
    ] = TransferMode.ALL.value,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Replace a task with another; the old one's dependents move to the new one."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.supersede(old_id, new_id, transfer_blocks)
    print(f"[green]Task {old_id} superseded by {new_id}[/green]")


@task_app.command("list")
def task_list(
    plan: Annotated[str | None, typer.Option("--plan", help="Filter by plan ID")] = None,
    spec: Annotated[
        str | None,
        typer.Option("--spec", help='Filter by spec ID ("none" for tasks whose plan has no spec)'),
    ] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    state: Annotated[DisplayStatus | None, _STATE_OPTION] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    render_view: Annotated[
        RenderView | None,
        typer.Option("--render", help="Render every listed task in this view instead of a table"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List tasks, filtered by plan, spec, stored status or derived state."""
    container = _get_container(_get_root(path))
    node_repo = container.get(NodeRepository)
    rows = _list_rows(container, NodeKind.TASK, status, state)
    if plan:
        children = set(node_repo.get_children(plan))
        rows = [r for r in rows if r["id"] in children]
    if spec:
        wanted = None if spec == "none" else spec
        rows = [r for r in rows if _task_spec_id(node_repo, r["id"]) == wanted]
    if render_view is not None:
        renderer = container.get(MarkdownRenderer)
        sys.stdout.write(
            "\n\n---\n\n".join(renderer.render(r["id"], view=render_view) for r in rows) + "\n"
        )
        return
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return

    table = Table(title="Tasks")
    table.add_column("ID", style="cyan")
    table.add_column("Title")
    table.add_column("State", style="yellow")
    table.add_column("Priority", justify="right")
    table.add_column("Models")
    for r in rows:
        table.add_row(
            escape(r["id"]),
            escape(r["title"]),
            r["state"],
            str(r["priority"]),
            escape(", ".join(r["acceptable_models"])),
        )
    print(table)


@task_app.command("depends")
def task_depends(
    task_id: str,
    add: Annotated[
        str | None,
        typer.Option(
            "--add",
            help=(
                "Comma-separated ids this node now depends on; an edge is satisfied once the "
                "dependency's code lands where this node builds"
            ),
        ),
    ] = None,
    remove: Annotated[
        str | None, typer.Option("--remove", help="Comma-separated ids to stop depending on")
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Add or remove dependency edges; nothing is written if any is refused."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)

    def ids(raw: str | None) -> list[str]:
        return [x.strip() for x in (raw or "").split(",") if x.strip()]

    to_add, to_remove = ids(add), ids(remove)
    if not to_add and not to_remove:
        raise typer.BadParameter("give --add and/or --remove")
    gated = [x for x in to_add if ":" in x]
    if gated:
        raise typer.BadParameter(
            f"{', '.join(gated)}: a dependency is a bare id; an edge waits for the "
            "dependency's code to land, so it carries no status gate"
        )
    with _refusing():
        deps = ops.set_dependencies(task_id, to_add, to_remove)
    print(f"[green]{task_id} depends on: {escape(', '.join(deps)) or '-'}[/green]")


@task_app.command("update")
def task_update(
    task_id: str,
    title: Annotated[str | None, typer.Option("--title")] = None,
    priority: Annotated[int | None, typer.Option("--priority", "-p")] = None,
    models: Annotated[
        str | None, typer.Option("--models", help="Comma-separated acceptable models")
    ] = None,
    repo: Annotated[str | None, typer.Option("--repo", help="Target repository directory")] = None,
    set_frontmatter: Annotated[list[str] | None, _SET_OPTION] = None,
    unset_frontmatter: Annotated[
        list[str] | None,
        typer.Option("--unset", help="Frontmatter key to remove, repeatable"),
    ] = None,
    review: Annotated[
        bool | None, typer.Option("--review/--no-review", help="A review step follows implement")
    ] = None,
    fix: Annotated[
        bool | None, typer.Option("--fix/--no-fix", help="A rejection is fixed by this node")
    ] = None,
    merge: Annotated[str | None, _MERGE_OPTION] = None,
    requires: Annotated[
        str | None,
        typer.Option("--requires", help="Comma-separated agent capabilities; '' clears them"),
    ] = None,
    land_order: Annotated[
        str | None,
        typer.Option("--land-order", help="Comma-separated repositories, for a plan or a spec"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Change a node's title, priority, models, repository, flags or frontmatter."""
    root = _get_root(path)
    ops = _get_container(root).get(Operations)
    frontmatter_set = _frontmatter_pairs(set_frontmatter, _UPDATE_FIELD_OPTIONS)
    with _refusing():
        changed = ops.update_node(
            task_id,
            title=title,
            priority=priority,
            models=_csv(models) if models is not None else None,
            repo=repo,
            frontmatter_set=frontmatter_set or None,
            frontmatter_unset=unset_frontmatter,
            review=review,
            fix=fix,
            merge=merge,
            requires=_csv(requires) if requires is not None else None,
            land_order=_csv(land_order) if land_order is not None else None,
        )
    print(f"[green]Updated {task_id}: {', '.join(changed)}[/green]")


@task_app.command("move")
def task_move(
    task_id: str,
    plan: Annotated[str, typer.Option("--plan", help="New parent plan ID")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Re-parent a task: drop its old plan's `contains` edge and add the new one."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.move_task(task_id, plan)
    print(f"[green]Moved {task_id} to {plan}[/green]")


@task_app.command("get")
def task_get(
    task_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    fields: Annotated[
        str | None,
        typer.Option(
            "--fields",
            help="Comma-separated keys to print, dotted selects nested; with --json or --yaml",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one node: its state, next step, dependencies, lease and jobs."""
    if fields is not None and not (json_output or yaml_output):
        _stderr.print("[red]--fields requires --json or --yaml[/red]")
        raise typer.Exit(code=1)
    container = _get_container(_get_root(path))
    node_repo = container.get(NodeRepository)
    task = node_repo.get_node(task_id)
    if not task:
        _stderr.print(f"[red]Task '{task_id}' not found[/red]")
        raise typer.Exit(code=1)
    view = _view(container)
    snapshot = view.snapshot
    with _refusing():
        state = view.display(task)
        superseded_by = view.superseded_by(task_id)
    deps = {d: node_repo.get_node(d) for d in node_repo.get_dependencies(task_id)}
    verifications = node_repo.get_verifications(task_id)
    if json_output or yaml_output:
        lease = container.get(RuntimeRepository).get_lease(task_id)
        merge = node_repo.get_section(task_id, "merge")
        is_decision = task.kind == NodeKind.DECISION
        waiting, awaiting = waits_on(snapshot, task)
        doc = _node_row(task, state)
        doc.update(
            {
                "spec_id": _task_spec_id(node_repo, task_id),
                "superseded_by": superseded_by,
                "next_action": _next_action(container, task),
                "frontmatter": task.frontmatter,
                "outcome": task.outcome.value if task.outcome else None,
                "verdict": task.verdict,
                "fix_for": task.fix_for.value if task.fix_for else None,
                "claimed_from": task.claimed_from.value if task.claimed_from else None,
                "review_cycles": task.review_cycles,
                "merge_attempts": task.merge_attempts,
                "step_failures": task.step_failures,
                "investigations": task.investigations,
                "resume_at": task.resume_at.value if task.resume_at else None,
                "branch": task.branch or f"tm/{task_id}",
                "backup": backup_of(task, merge.content if merge else ""),
                "requires": task.requires,
                "land_order": task.land_order,
                "landing_chain": [] if is_decision else landing_chain(snapshot, task_id),
                "lands_on": None if is_decision else snapshot.nodes[task_id].top,
                "depends_on": [
                    {"id": d, "status": n.status.value} if n else {"id": d} for d, n in deps.items()
                ],
                "blocked_by": [d for d, n in deps.items() if n is None] + waiting,
                "awaiting_decisions": awaiting,
                "conditions": [
                    c.model_dump(mode="json", exclude={"node_id"})
                    for c in node_repo.get_conditions(task_id)
                ],
                "declared_files": node_repo.declared_files(task_id),
                "checks": [
                    c.model_dump(mode="json", exclude={"node_id"})
                    for c in node_repo.get_checks(task_id)
                ],
                "notes": [n.text for n in node_repo.get_notes(task_id)],
                "sections": [s.section_key for s in node_repo.get_all_sections(task_id)],
                "verifications": [
                    {
                        "type": v.verification_type.value,
                        "target_path": v.target_path,
                        "expected_pattern": v.expected_pattern,
                    }
                    for v in verifications
                ],
                "lease": _lease_doc(task_id, lease, path) if lease else None,
                "jobs": [
                    j.model_dump(mode="json")
                    for j in container.get(JobRepository).for_node(task_id)
                ],
            }
        )
        if fields is not None:
            doc = _pick_fields(doc, fields)
        _emit(doc, yaml_output)
        return
    print(f"[bold cyan]Task:[/] {task.id}")
    print(f"[bold]Title:[/] {escape(task.title)}")
    print(f"[bold]Status:[/] {task.status.value}")
    print(f"[bold]State:[/] {state}")
    if superseded_by:
        print(f"[bold]Superseded by:[/] {superseded_by['id']} ({superseded_by['status']})")
    print(f"[bold]Priority:[/] {task.priority}")
    print(f"[bold]Models:[/] {escape(', '.join(task.acceptable_models))}")
    if deps:
        print(f"[bold]Depends On:[/] {escape(', '.join(deps))}")
    if verifications:
        v_str = ", ".join(f"{v.verification_type.value}:{v.target_path}" for v in verifications)
        print(f"[bold]Verifications:[/] {escape(v_str)}")


def _known_harness(claims: Claims, harness: str | None) -> None:
    try:
        require_harness(harness or claims.config.harness, claims.config)
    except UnknownHarness as exc:
        raise typer.BadParameter(str(exc), param_hint="--harness") from exc


@task_app.command("start")
def task_start(
    node_id: str,
    agent: Annotated[str, typer.Option("--agent", help="Agent identifier")],
    session: Annotated[str, typer.Option("--session", help="Dispatching session identifier")],
    ttl: Annotated[
        int | None, typer.Option("--ttl", min=1, help="Lease seconds (default: lease_ttl.<action>)")
    ] = None,
    worktree_dir: Annotated[
        Path | None,
        typer.Option(
            "--worktree-dir",
            help="Where an implement or fix step cuts its worktree (default: config worktree_dir)",
        ),
    ] = None,
    harness: Annotated[
        str | None,
        typer.Option("--harness", help="The harness that runs the step (default: config harness)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML (default)")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Claim the node's next step and print it; `blocked` exits 3 and writes nothing."""
    claims = _claims(_get_root(path), agent)
    with _refusing():
        _known_harness(claims, harness)
        result = claims.start(
            node_id, agent, session, ttl, worktree_dir=worktree_dir, harness=harness
        )
    _emit(
        {
            "action": result.action.value,
            "reason": result.reason,
            "model": result.model,
            "route": result.route,
            **({"model_note": result.model_note} if result.model_note else {}),
            "job": result.job,
            "repos": list(result.repos),
            "branch": result.branch,
            "base": result.base,
            "bases": result.bases,
            "remotes": result.remotes,
            "squashes": result.squashes,
            "sparse": result.sparse,
            "worktree": result.worktree,
            "worktrees": result.worktrees,
            "token": result.token,
            # On stdout, never stderr: a dispatcher reads `--json 2>&1` as one document.
            **({"codegraph": result.codegraph} if result.codegraph else {}),
        },
        as_yaml=yaml_output or not json_output,
    )
    if result.action == Action.BLOCKED:
        raise typer.Exit(code=3)


@task_app.command("complete")
def task_complete(
    node_id: str,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    superseded_by: Annotated[
        str | None,
        typer.Option(
            "--superseded-by",
            help="Ends an investigation by splitting the node: comma-separated replacement IDs",
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Close an implement, a fix or an investigate step."""
    with _refusing():
        status = _claims(_get_root(path), agent).complete(
            node_id, agent=agent, token=token, superseded_by=_csv(superseded_by)
        )
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("review")
def task_review(
    node_id: str,
    approve: Annotated[bool, typer.Option("--approve")] = False,
    reject: Annotated[bool, typer.Option("--reject")] = False,
    clean: Annotated[
        bool, typer.Option("--clean", help="Nothing was found: no finding was recorded")
    ] = False,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Close a review step over the findings recorded since the claim, or --clean."""
    if approve == reject:
        raise typer.BadParameter("give exactly one of --approve or --reject")
    with _refusing():
        status = _claims(_get_root(path), agent).review(
            node_id, approve, clean, agent=agent, token=token
        )
    print(f"[green]{node_id} is {status.value}[/green]")


_AgentOption = Annotated[
    str | None, typer.Option("--agent", help="Refused unless the node's live lease is this agent's")
]
_TokenOption = Annotated[
    str | None, typer.Option("--token", help="Refused unless the node's live lease is this claim's")
]


@check_app.command("add")
def check_add(
    node_id: str,
    deleted: Annotated[
        str,
        typer.Option(
            "--deleted", help="What was deleted: <file>:<line> of the diff, one operand or branch"
        ),
    ],
    red: Annotated[
        str | None, typer.Option("--red", help="The test that failed with it deleted")
    ] = None,
    green: Annotated[
        bool, typer.Option("--green", help="Every test still passed with it deleted")
    ] = False,
    waive: Annotated[
        str | None,
        typer.Option("--waive", help="The line is no guard: why no test can fail without it"),
    ] = None,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Record one red-check deletion of the implement or fix step holding the node."""
    if [red is not None, green, waive is not None].count(True) != 1:
        raise typer.BadParameter("give exactly one of --red <test>, --green or --waive <why>")
    with _refusing():
        added = _claims(_get_root(path), agent).add_check(
            node_id, deleted, red, agent=agent, token=token, waived=waive
        )
    print(added.number)


@check_app.command("list")
def check_list(
    node_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A node's red-check deletions, in the order they were recorded."""
    node_repo = _get_container(_get_root(path)).get(NodeRepository)
    if node_repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    rows = [c.model_dump(mode="json", exclude={"node_id"}) for c in node_repo.get_checks(node_id)]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    table = Table(title=f"Checks of {escape(node_id)}")
    for column in ("#", "Deleted", "Result", "Test"):
        table.add_column(column)
    for r in rows:
        table.add_row(str(r["number"]), escape(r["deleted"]), r["result"], escape(r["test"] or ""))
    print(table)


@note_app.command("add")
def note_add(
    node_id: str,
    text: str,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Leave one line on the node from the implement, fix or investigate step holding it."""
    with _refusing():
        added = _claims(_get_root(path), agent).add_note(node_id, text, agent=agent, token=token)
    print(added.number)


@note_app.command("list")
def note_list(
    node_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A node's notes, oldest first."""
    node_repo = _get_container(_get_root(path)).get(NodeRepository)
    if node_repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    notes = node_repo.get_notes(node_id)
    if json_output or yaml_output:
        _emit([n.model_dump(mode="json", exclude={"node_id"}) for n in notes], yaml_output)
        return
    for n in notes:
        print(f"{n.number}. {escape(n.text)}")


@finding_app.command("add")
def finding_add(
    node_id: str,
    at: Annotated[str, typer.Option("--at", help="Where it is: <file>:<symbol>")],
    breaks: Annotated[str, typer.Option("--breaks", help="What breaks, in one line")],
    blocking: Annotated[
        bool, typer.Option("--blocking", help="The node must not land as it is")
    ] = False,
    minor: Annotated[
        bool, typer.Option("--minor", help="Landing as it is breaks nothing; fixed after")
    ] = False,
    rule: Annotated[
        str | None, typer.Option("--rule", help="The written rule that would have prevented it")
    ] = None,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Record one finding of the review step holding the node; prints its number."""
    if blocking == minor:
        raise typer.BadParameter("give exactly one of --blocking or --minor")
    severity = Severity.BLOCKING if blocking else Severity.MINOR
    with _refusing():
        found = _claims(_get_root(path), agent).add_finding(
            node_id, severity, at, breaks, rule, agent=agent, token=token
        )
    print(found.number)


@finding_app.command("close")
def finding_close(
    node_id: str,
    number: int,
    commit: Annotated[str, typer.Option("--commit", help="The commit on the branch that fixed it")],
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a finding with the commit that fixed it."""
    with _refusing():
        _claims(_get_root(path), agent).answer_finding(
            node_id, number, FindingState.CLOSED, commit, agent=agent, token=token
        )
    print(f"[green]{node_id} #{number} is closed[/green]")


@finding_app.command("dispute")
def finding_dispute(
    node_id: str,
    number: int,
    evidence: Annotated[
        str, typer.Option("--evidence", help="What was read that refutes it, and the search")
    ],
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a finding judged wrong with the evidence that refutes it; the code stays."""
    with _refusing():
        _claims(_get_root(path), agent).answer_finding(
            node_id, number, FindingState.DISPUTED, evidence, agent=agent, token=token
        )
    print(f"[green]{node_id} #{number} is disputed[/green]")


@finding_app.command("reopen")
def finding_reopen(
    node_id: str,
    number: int,
    agent: _AgentOption = None,
    token: _TokenOption = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Open an answered finding again, when the review finds it still holds."""
    with _refusing():
        _claims(_get_root(path), agent).reopen_finding(node_id, number, agent=agent, token=token)
    print(f"[green]{node_id} #{number} is open[/green]")


@finding_app.command("list")
def finding_list(
    node_id: str,
    open_only: Annotated[bool, typer.Option("--open", help="Only those still open")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A node's findings, with the number each answer names."""
    node_repo = _get_container(_get_root(path)).get(NodeRepository)
    if node_repo.get_node(node_id) is None:
        _stderr.print(f"[red]Node '{node_id}' not found[/red]")
        raise typer.Exit(code=1)
    rows = [
        f.model_dump(mode="json", exclude={"node_id"})
        for f in node_repo.get_findings(node_id)
        if not open_only or f.state == FindingState.OPEN
    ]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    table = Table(title=f"Findings of {escape(node_id)}")
    for column in ("#", "Severity", "State", "At", "Breaks", "Answer"):
        table.add_column(column)
    for r in rows:
        table.add_row(
            str(r["number"]),
            str(r["severity"]),
            str(r["state"]),
            escape(str(r["at"])),
            escape(str(r["breaks"])),
            escape(str(r["answer"] or "")),
        )
    print(table)


@task_app.command("release")
def task_release(
    node_id: str,
    blocked: Annotated[
        bool, typer.Option("--blocked", help="The step stopped on what the flags below name")
    ] = False,
    depends: Annotated[
        str | None, typer.Option("--depends", help="Comma-separated ids it now waits on")
    ] = None,
    decision: Annotated[
        str | None, typer.Option("--decision", help="The question it now waits on")
    ] = None,
    option: Annotated[
        list[str] | None,
        typer.Option("--option", help="'key|Label|description|effect' for --decision, repeatable"),
    ] = None,
    recommend: Annotated[str | None, typer.Option("--recommend")] = None,
    needs: Annotated[
        str | None, typer.Option("--needs", help="The state a --command condition checks")
    ] = None,
    command: Annotated[
        str | None, typer.Option("--command", help="Exits 0 once --needs holds")
    ] = None,
    stage: Annotated[
        ConditionStage, typer.Option("--stage", help="claim or landing")
    ] = ConditionStage.CLAIM,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Give a step back. Alone it is a transient failure, counted; with --blocked it names what
    the node now waits on and writes it in the same call."""
    named = bool(_csv(depends) or decision or needs or command)
    if named and not blocked:
        raise typer.BadParameter("--depends, --decision and --needs/--command go with --blocked")
    if blocked and not named:
        raise typer.BadParameter(
            "--blocked names what the node waits on: --depends <ids>, --decision <question> "
            "or --needs <state> --command <check>"
        )
    if (needs is None) != (command is None):
        raise typer.BadParameter("--needs and --command go together")
    blocker = (
        Blocker(
            depends=_csv(depends),
            decision=(
                DecisionSpec(question=decision, options=option or [], recommend=recommend)
                if decision
                else None
            ),
            condition=(
                Condition(node_id=node_id, idx=0, needs=needs, command=command, stage=stage)
                if needs is not None and command is not None
                else None
            ),
        )
        if blocked
        else None
    )
    with _refusing():
        status = _claims(_get_root(path), agent).release(
            node_id, blocked=blocker, agent=agent, token=token
        )
    print(f"[green]{node_id} is {status.value}[/green]")


# Far inside any lease's TTL, so a command wrapped in `tm task heartbeat` never outlives its lease.
_BEAT_SECONDS = 60


@task_app.command("heartbeat")
def task_heartbeat(
    node_id: Annotated[
        str | None, typer.Argument(help="Node ID (optional inside its worktree)")
    ] = None,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="After `--`, a command to run while the lease is kept alive; exits with its code"
        ),
    ] = None,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Extend the live lease on a node, inside its worktree with no id; with a command after
    `--`, keep extending it until the command exits."""
    root = _get_root(path)
    runtime = _get_container(root).get(RuntimeRepository)
    tid = _resolve_task_id(runtime, node_id)
    claims = _claims(root, agent)
    lease = runtime.get_lease(tid)
    with _refusing():
        if lease is not None:
            claims.own(tid, lease, agent, token)
        alive = claims.heartbeat(tid)
    if not alive or lease is None:
        _stderr.print(f"[red]No live lease on {escape(tid)}[/red]")
        raise typer.Exit(code=1)
    if not command:
        print(f"[green]Heartbeat recorded for {tid}[/green]")
        return
    proc = subprocess.Popen([*ConfigStore(root).wrapper(), *command])
    while True:
        try:
            raise typer.Exit(code=proc.wait(timeout=_BEAT_SECONDS))
        except subprocess.TimeoutExpired:
            pass
        try:
            current = runtime.get_lease(tid)
            # Pinned to the claim it started under: a successor's lease is never extended.
            if current is not None:
                claims.own(tid, current, agent, lease.token)
            if claims.heartbeat(tid):
                continue
            why = f"No live lease on {tid}"
        except (OperationError, StateSchemaTooNew) as exc:
            why = str(exc)
        proc.terminate()
        proc.wait()
        _stderr.print(f"[red]{escape(why)}: the command was stopped[/red]")
        raise typer.Exit(code=1)


@task_app.command("reopen")
def task_reopen(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why, and what to do differently")],
    new_branch: Annotated[
        bool, typer.Option("--new-branch", help="Rename the old branch to <branch>@<n>")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """From FAILED, DEFERRED or ABANDONED back into the cycle, keeping the branch; a COMPLETED
    spec or plan back to READY for new children, on its own branch, the target merged in."""
    with _refusing():
        status = _claims(_get_root(path)).reopen(node_id, note, new_branch=new_branch)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("reset")
def task_reset(
    node_id: str,
    to: Annotated[
        Status,
        typer.Option("--to", help="READY, IMPLEMENTED, REVIEWED, FIXED, LANDED or COMPLETED"),
    ],
    note: Annotated[str, typer.Option("--note", help="Why the stored state was wrong")],
    outcome: Annotated[
        Outcome | None,
        typer.Option("--outcome", help="For REVIEWED: approve, reject or merge_failed"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """A ledgered repair of a node with no live lease or job."""
    with _refusing():
        status = _claims(_get_root(path)).reset(node_id, to, note, outcome=outcome)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("defer")
def task_defer(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why, and until when")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Set a node aside until `tm task reopen` brings it back."""
    with _refusing():
        status = _claims(_get_root(path)).defer(node_id, note)
    print(f"[green]{node_id} is {status.value}[/green]")


@task_app.command("abandon")
def task_abandon(
    node_id: str,
    note: Annotated[str, typer.Option("--note", help="Why it is dropped")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Drop a node; `tm task reopen` brings it back."""
    with _refusing():
        status = _claims(_get_root(path)).abandon(node_id, note)
    print(f"[green]{node_id} is {status.value}[/green]")


@condition_app.command("add")
def condition_add(
    node_id: str,
    needs: Annotated[str, typer.Option("--needs", help="The state outside the corpus")],
    command: Annotated[str, typer.Option("--command", help="Exits 0 once the state holds")],
    stage: Annotated[
        ConditionStage, typer.Option("--stage", help="claim or landing")
    ] = ConditionStage.CLAIM,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Make a node wait until a command exits 0."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        added = ops.add_condition(node_id, needs, command, stage)
    print(f"[green]Added condition {added.idx} to {node_id}[/green]")


@condition_app.command("remove")
def condition_remove(
    node_id: str,
    idx: int,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove a condition by its index."""
    ops = _get_container(_get_root(path)).get(Operations)
    with _refusing():
        ops.remove_condition(node_id, idx)
    print(f"[green]Removed condition {idx} from {node_id}[/green]")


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


def _lease_doc(task_id: str, lease: Lease, path: Path | None) -> dict[str, Any]:
    """The lease with what a claim printed beyond it, so a reader that lost the claim's output
    can rebuild it: the repositories the step touches, each one's base and remote."""
    base = lease.model_dump(mode="json", exclude={"task_id"})
    if lease.action is None:
        return base
    claims = _claims(_get_root(path))
    node = claims.node(task_id)
    action = Action(lease.action)
    repos = claims.step_repos(node, action)
    worktrees = claims.step_worktrees(node, action, repos, lease.worktree_path)
    return {
        **base,
        "repos": repos,
        "worktrees": worktrees,
        "sparse": claims.lease_sparse(node, action, repos, worktrees),
        "squashes": claims.squashes_of(node, action, repos),
        "bases": {r: claims.target_of(task_id, r) for r in repos},
        "remotes": {r: claims.config.remote(r) for r in repos},
    }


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


@job_app.command("status")
def job_status(
    job_id: str,
    wait: Annotated[
        int,
        typer.Option("--wait", min=0, help="Block up to this many seconds while the job runs"),
    ] = 0,
    fields: Annotated[
        str | None,
        typer.Option("--fields", help="Comma-separated keys to print; dotted selects nested"),
    ] = None,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a landing or sync job; with --wait, once it leaves `running` or the time is up."""
    jobs = _get_container(_get_root(path)).get(JobRepository)
    deadline = time.monotonic() + wait
    job = jobs.get(job_id)
    while job is not None and job.state == JobState.RUNNING:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(1.0, left))
        job = jobs.get(job_id)
    if job is None:
        _stderr.print(f"[red]No job '{escape(job_id)}'[/red]")
        raise typer.Exit(code=1)
    doc = job.model_dump(mode="json")
    if fields is not None:
        doc = _pick_fields(doc, fields)
    _emit(doc, yaml_output)


@job_app.command("list")
def job_list(
    node: Annotated[str | None, typer.Option("--node", help="Only this node's jobs")] = None,
    state: Annotated[
        list[JobState] | None, typer.Option("--state", help="Only jobs in this state, repeatable")
    ] = None,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Landing and sync jobs, oldest first."""
    jobs = _get_container(_get_root(path)).get(JobRepository).list_jobs(node, state or None)
    if json_output or yaml_output:
        _emit([job.model_dump(mode="json") for job in jobs], yaml_output)
        return
    _print_jobs("Jobs", jobs)


@job_app.command("resume")
def job_resume(
    job_id: str,
    own_defect: Annotated[
        str | None, typer.Option("--own-defect", help="The node's own defect, as a finding")
    ] = None,
    push: Annotated[
        bool, typer.Option("--push", help="An unattributed red is not this node's: push")
    ] = False,
    agent: Annotated[
        str | None,
        typer.Option("--agent", help="Refused unless the node's live lease is this agent's"),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Refused unless the node's live lease is this claim's"),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """How an agent finishes a landing or sync job that stopped for it."""
    if own_defect is not None and push:
        raise typer.BadParameter("--own-defect and --push contradict each other")
    landing = _landing(_get_root(path), agent)
    with _refusing():
        state = landing.resume(job_id, own_defect=own_defect, push=push, agent=agent, token=token)
    print(f"[green]Job {job_id}: {state.value}[/green]")


@land_app.command("start")
def land_start(
    node_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Start the landing of a node a merge claim holds, as a detached job, and print its id."""
    landing = _landing(_get_root(path))
    with _refusing():
        job_id = landing.start_land(node_id)
    sys.stdout.write(f"{job_id}\n")


@section_app.command("get")
def section_get(
    qualified_path: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one section of a node, or all of them; the header goes to stderr."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    qp = QualifiedPath.parse(qualified_path)

    if not qp.section_key:
        secs = node_repo.get_all_sections(qp.node_id)
        if not secs:
            print(f"[yellow]No sections found for node '{escape(qp.node_id)}'[/yellow]")
            return
        for s in secs:
            sys.stdout.write(f"{s.header}\n{s.content}\n\n")
        return

    sec = node_repo.get_section(qp.node_id, qp.section_key)
    if not sec:
        _stderr.print(f"[red]Section '{qp.section_key}' not found on node '{qp.node_id}'[/red]")
        raise typer.Exit(code=1)
    # Header on stderr, content alone on stdout, no added newline: `tm section get id:key > f`
    # then `tm section set id:key -f f` round-trips byte-identical.
    if sec.header:
        sys.stderr.write(f"{sec.header}\n")
    sys.stdout.write(sec.content)


@section_app.command("set")
def section_set(
    qualified_path: str,
    content: Annotated[str | None, typer.Argument(help="Section content")] = None,
    content_opt: Annotated[
        str | None, typer.Option("--content", help="Section content text")
    ] = None,
    file: Annotated[
        typer.FileText | None,
        typer.Option("--file", "-f", encoding="utf-8", help="Read content from file, - for stdin"),
    ] = None,
    header: Annotated[str | None, typer.Option("--header", help="Section markdown header")] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write a section of a node from an argument, --content or --file."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    qp = QualifiedPath.parse(qualified_path)

    if not qp.section_key:
        _stderr.print(
            f"[red]Qualified path must include section key (e.g. {qp.node_id}:steps)[/red]"
        )
        raise typer.Exit(code=1)

    if file:
        text_content = file.read()
    elif content_opt is not None:
        text_content = content_opt
    elif content is not None:
        text_content = content
    else:
        _stderr.print("[red]Give the content as an argument, --content or --file[/red]")
        raise typer.Exit(code=1)

    # Without --header the stored one stays, so `section get | section set --file -` round-trips.
    stored = container.get(NodeRepository).get_section(qp.node_id, qp.section_key)
    with _refusing():
        ops.set_section(
            qp.node_id, qp.section_key, text_content, header or (stored.header if stored else None)
        )
    print(f"[green]Saved section {qualified_path}[/green]")


@section_app.command("remove")
def section_remove(
    qualified_path: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Delete a section from a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    qp = QualifiedPath.parse(qualified_path)

    if not qp.section_key:
        _stderr.print(
            f"[red]Qualified path must include section key (e.g. {qp.node_id}:steps)[/red]"
        )
        raise typer.Exit(code=1)
    with _refusing():
        ops.remove_section(qp.node_id, qp.section_key)
    print(f"[green]Removed section {qualified_path}[/green]")


@run_app.command("list")
def run_list(
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Every live lease, locked file and running or stopped job."""
    container = _get_container(_get_root(path))
    runtime_repo = container.get(RuntimeRepository)
    leases = runtime_repo.list_leases()
    locks = runtime_repo.list_locks()
    jobs = container.get(JobRepository).list_jobs(states=LIVE_JOBS)
    if json_output or yaml_output:
        _emit(
            {
                "leases": [lease.model_dump(mode="json") for lease in leases],
                "locks": [lock.model_dump(mode="json") for lock in locks],
                "jobs": [job.model_dump(mode="json") for job in jobs],
            },
            yaml_output,
        )
        return

    table_leases = Table(title="Active Leases")
    for column in ("Node ID", "Action", "Agent ID", "Session ID", "Worktree", "Last Heartbeat"):
        table_leases.add_column(column)
    for lease in leases:
        table_leases.add_row(
            lease.task_id,
            lease.action.value if lease.action else "-",
            lease.agent_id,
            lease.session_id,
            lease.worktree_path or "-",
            lease.last_heartbeat.isoformat(),
        )
    print(table_leases)

    table_locks = Table(title="Locked Files")
    table_locks.add_column("File Path", style="green")
    table_locks.add_column("Node ID", style="cyan")
    table_locks.add_column("Lock Type")
    for lock in locks:
        table_locks.add_row(lock.file_path, lock.task_id, lock.lock_type.value)
    print(table_locks)
    _print_jobs("Live Jobs", jobs)


def _print_jobs(title: str, jobs: list[Job]) -> None:
    table = Table(title=title)
    for column in ("Job ID", "Kind", "Node ID", "Repo", "Target", "State", "Step", "Heartbeat"):
        table.add_column(column)
    for job in jobs:
        table.add_row(
            escape(job.id),
            job.kind.value,
            escape(job.node_id),
            escape(job.repo),
            escape(job.target),
            job.state.value,
            escape(job.step or "-"),
            job.heartbeat.isoformat(),
        )
    print(table)


def _archive_due(root: Path) -> None:
    def warn(spec_id: str, exc: Exception) -> None:
        sys.stderr.write(f"warning: spec {spec_id} was not archived: {type(exc).__name__}\n")

    archive_due(root, datetime.now(tz=UTC), warn)


@run_app.command("sweep")
def run_sweep(
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Return every step whose lease expired to the status it was claimed from."""
    root = _get_root(path)
    _get_container(root)
    _archive_due(root)
    swept = _claims(root).sweep()
    if swept:
        print(f"[yellow]Swept {len(swept)} expired lease(s): {', '.join(swept)}[/yellow]")
    else:
        print("[green]No expired leases found.[/green]")


_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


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
    out += [f"H {' '.join(held.split())}" for held in data.get("held", [])]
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


@verify_app.command("add")
def verify_add(
    task_id: str,
    type: Annotated[
        VerificationType,
        typer.Option("--type", "-t", help="Verification type (e.g. file_exists, test_command)"),
    ],
    target: Annotated[str, typer.Option("--target", help="Target path or command")],
    pattern: Annotated[
        str | None, typer.Option("--pattern", help="Expected pattern or test command")
    ] = None,
    query_json: Annotated[
        str | None,
        typer.Option(
            "--query-json", help='A codegraph_query\'s flags as a JSON object: {"kind": "function"}'
        ),
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Add a check to a task: a path, a symbol, a test command or a codegraph query."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.add_verification(task_id, type, target, pattern, query_json)
    print(f"[green]Added {type.value} verification to task {task_id}[/green]")


@verify_app.command("list")
def verify_list(
    task_id: str,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List a task's verifications with the ids `tm verify remove` takes."""
    root = _get_root(path)
    node_repo = _get_container(root).get(NodeRepository)
    if node_repo.get_node(task_id) is None:
        _stderr.print(f"[red]Task '{task_id}' not found[/red]")
        raise typer.Exit(code=1)
    rows = [
        {
            "id": v.id,
            "type": v.verification_type.value,
            "target_path": v.target_path,
            "expected_pattern": v.expected_pattern,
            "codegraph_query_json": v.codegraph_query_json,
        }
        for v in node_repo.get_verifications(task_id)
    ]
    if json_output or yaml_output:
        _emit(rows, yaml_output)
        return
    table = Table(title=f"Verifications of {escape(task_id)}")
    for column in ("ID", "Type", "Target", "Pattern"):
        table.add_column(column)
    for r in rows:
        table.add_row(
            str(r["id"]),
            str(r["type"]),
            escape(str(r["target_path"])),
            escape(str(r["expected_pattern"] or "")),
        )
    print(table)


@verify_app.command("remove")
def verify_remove(
    task_id: str,
    verification_id: int,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove one verification by the id `tm verify list` shows."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.remove_verification(task_id, verification_id)
    print(f"[green]Removed verification {verification_id} from {escape(task_id)}[/green]")


@verify_app.command("run")
def verify_run(
    task_id: Annotated[str | None, typer.Argument(help="Task ID to verify")] = None,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help=(
                "Git ref to check the task's path verifications against (e.g. tm/<task-id>), "
                "read as-is with no fetch. Default: the node's own branch tm/<task-id> until it "
                "lands, then <remote>/<the branch the task's chain lands on>, fetched first, or "
                "that local branch with no remote. Exported to a test_command as TM_VERIFY_REF either way."
            ),
        ),
    ] = None,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Run a task's checks against a ref; exit 1 when any fails, 2 when it has none."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    runtime_repo = container.get(RuntimeRepository)

    target_tid = task_id
    if not target_tid:
        try:
            target_tid = _resolve_task_id(runtime_repo, None)
        except typer.BadParameter:
            target_tid = None

    try:
        sets = ops.verify_sets(target_tid, ref=ref)
    except OperationError as exc:
        _stderr.print(f"[yellow]{escape(str(exc))}[/yellow]")
        raise typer.Exit(code=2) from exc
    all_passed = all(s.passed for s in sets)

    if json_output or yaml_output:
        _emit(
            {
                "passed": all_passed,
                "results": [dataclasses.asdict(r) for s in sets for r in s.results],
            },
            yaml_output,
        )
        raise typer.Exit(code=0 if all_passed else 1)

    for done in sets:
        for r in done.results:
            typer.echo(result_line(r))
        typer.echo(f"ran {len(done.results)} rows in {done.seconds:.1f} s, {done.cached} cached")

    if not all_passed:
        raise typer.Exit(code=1)


@decision_app.command("add")
def decision_add(
    question: str,
    slug: Annotated[str | None, typer.Option("--slug", "-s")] = None,
    priority: Annotated[int, typer.Option("--priority", "-p")] = 50,
    context: Annotated[str | None, typer.Option("--context")] = None,
    context_file: Annotated[Path | None, typer.Option("--context-file")] = None,
    option: Annotated[
        list[str] | None,
        typer.Option("--option", help="'key|Label|description|effect', repeatable"),
    ] = None,
    recommend: Annotated[str | None, typer.Option("--recommend")] = None,
    no_custom: Annotated[bool, typer.Option("--no-custom")] = False,
    raised_by: Annotated[str | None, typer.Option("--raised-by")] = None,
    blocks: Annotated[str | None, typer.Option("--blocks", help="Comma-separated task ids")] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Raise a question for a person to answer, optionally holding tasks until it is answered."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    ctx = context_file.read_text(encoding="utf-8") if context_file else context
    blocked = [t.strip() for t in blocks.split(",") if t.strip()] if blocks else []
    with _refusing():
        decision_id = ops.add_decision(
            question, slug, priority, ctx, option, recommend, not no_custom, raised_by, blocked
        )
    print(f"[green]Raised decision {decision_id}[/green]")


@decision_app.command("list")
def decision_list(
    status: Annotated[
        str | None, typer.Option("--status", help="open, answered or withdrawn")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List decisions, optionally by status."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    decisions = node_repo.list_nodes(kind=NodeKind.DECISION)
    status_map = {
        "open": DecisionStatus.OPEN,
        "answered": DecisionStatus.ANSWERED,
        "withdrawn": DecisionStatus.WITHDRAWN,
    }
    if status:
        wanted = status_map.get(status.lower())
        if wanted is None:
            raise typer.BadParameter("--status is one of: open, answered, withdrawn")
        decisions = [d for d in decisions if stored_status(d) == wanted]
    if json_output or yaml_output:
        _emit([_node_row(d) for d in decisions], yaml_output)
        return
    table = Table(title="Decisions")
    table.add_column("ID", style="cyan")
    table.add_column("Question")
    table.add_column("Status", style="yellow")
    table.add_column("Priority", justify="right")
    for d in decisions:
        label = DECISION_STATUS_LABELS.get(cast("DecisionStatus", d.status), d.status.value)
        table.add_row(escape(d.id), escape(d.title), label, str(d.priority))
    print(table)


@decision_app.command("get")
def decision_get(
    decision_id: str,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print one decision, its options and its answer."""
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)
    node = node_repo.get_node(decision_id)
    if node is None or node.kind != NodeKind.DECISION:
        _stderr.print(f"[red]Decision '{decision_id}' not found[/red]")
        raise typer.Exit(code=1)
    data = read_decision(node)
    label = DECISION_STATUS_LABELS.get(cast("DecisionStatus", node.status), node.status.value)
    if json_output or yaml_output:
        doc = _node_row(node)
        doc["decision"] = json.loads(data.model_dump_json())
        doc["blocked_tasks"] = node_repo.get_blocked_by(decision_id)
        _emit(doc, yaml_output)
        return
    print(f"[bold cyan]Decision:[/] {node.id}")
    print(f"[bold]Question:[/] {escape(node.title)}")
    print(f"[bold]Status:[/] {label}")
    for opt in data.options:
        mark = " (recommended)" if opt.recommended else ""
        print(f"  - {opt.key}: {escape(opt.label)}{mark}")
    if data.answer:
        print(f"[bold]Answer:[/] {escape(data.answer.option or data.answer.text)}")


@decision_app.command("answer")
def decision_answer(
    decision_id: str,
    option: Annotated[str | None, typer.Option("--option")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    custom: Annotated[str | None, typer.Option("--custom")] = None,
    rationale: Annotated[str, typer.Option("--rationale")] = "",
    by: Annotated[str, typer.Option("--by")] = "cli",
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Answer a decision with an option or free text; the tasks it held become claimable."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    if (option is None) == (custom is None):
        raise typer.BadParameter("give --option <key> or --custom <text>, not both or neither")
    text = custom if custom is not None else (note or "")
    with _refusing():
        ops.answer_decision(decision_id, option, text, rationale, by)
    print(f"[green]Answered {decision_id}[/green]")


@decision_app.command("reopen")
def decision_reopen(
    decision_id: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Reopen an answered decision; the tasks it held wait again."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.reopen_decision(decision_id)
    print(f"[green]Reopened {decision_id}[/green]")


@decision_app.command("withdraw")
def decision_withdraw(
    decision_id: str,
    reason: Annotated[str, typer.Option("--reason")] = "",
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Withdraw a decision that no longer needs an answer."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.withdraw_decision(decision_id, reason)
    print(f"[green]Withdrew {decision_id}[/green]")


@decision_app.command("block")
def decision_block(
    decision_id: str,
    tasks: Annotated[str, typer.Option("--tasks", help="Comma-separated task ids")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Make tasks wait on a decision."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    ids = [t.strip() for t in tasks.split(",") if t.strip()]
    with _refusing():
        ops.link_decision(decision_id, add=ids)
    print(f"[green]{', '.join(ids)} now wait on {decision_id}[/green]")


@decision_app.command("unblock")
def decision_unblock(
    decision_id: str,
    tasks: Annotated[str, typer.Option("--tasks", help="Comma-separated task ids")],
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Stop tasks waiting on a decision."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    ids = [t.strip() for t in tasks.split(",") if t.strip()]
    with _refusing():
        ops.link_decision(decision_id, remove=ids)
    print(f"[green]{', '.join(ids)} no longer wait on {decision_id}[/green]")


@app.command("attach")
def attach_cmd(
    node_id: str,
    file: Path,
    caption: Annotated[str, typer.Option("--caption")] = "",
    source: Annotated[str | None, typer.Option("--source")] = None,
    replace: Annotated[
        str | None, typer.Option("--replace", help="Asset name to re-capture")
    ] = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Copy a file into the estate as an asset of a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        entry = ops.attach(node_id, file, caption, source, replace)
    print(f"[green]Attached {entry['asset']} to {node_id}[/green]")


@app.command("detach")
def detach_cmd(
    node_id: str,
    asset: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove an asset from a node."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        ops.detach(node_id, asset)
    print(f"[green]Detached {asset} from {node_id}[/green]")


@app.command("attachments")
def attachments_cmd(
    node_id: str,
    check: Annotated[bool, typer.Option("--check", help="Re-hash project-file sources")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """List a node's assets; --check re-hashes the ones copied from project files."""
    root = _get_root(path)
    container = _get_container(root)
    ops = container.get(Operations)
    with _refusing():
        entries = ops.list_attachments(node_id, check)
    if json_output or yaml_output:
        _emit(entries, yaml_output)
        return
    table = Table(title=f"Attachments of {escape(node_id)}")
    for column in ("Asset", "Name", "Caption", "Source", "State"):
        table.add_column(column)
    for e in entries:
        source = e.get("source") or {}
        table.add_row(
            escape(str(e.get("asset"))),
            escape(str(e.get("name"))),
            escape(str(e.get("caption") or "")),
            escape(str(source.get("uri") or "-")),
            escape(str(source.get("state") or "-")),
        )
    print(table)


@app.command("next")
def next_tasks(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of tasks")] = 5,
    strategy: Annotated[
        RecommendationStrategy, typer.Option("--strategy", help="Scoring strategy")
    ] = RecommendationStrategy.BALANCED,
    plan: Annotated[str | None, typer.Option("--plan", help="Filter by plan ID")] = None,
    spec: Annotated[
        str | None,
        typer.Option("--spec", help='Filter by spec ID ("none" for tasks whose plan has no spec)'),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Filter by acceptable model")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[
        bool, typer.Option("--yaml", help="Output as YAML (fewer tokens than JSON)")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """What can be worked on now, scored. The owner's own queue is `tm decision list --status open`,
    not this command: an open decision blocks its task out of `next` until it is answered."""
    root = _get_root(path)
    container = _get_container(root)
    _archive_due(root)
    heuristics = container.get(RecommendationEngine)

    ranked = heuristics.get_next_tasks(
        plan_id=plan, spec_id=spec, model_filter=model, strategy=strategy, limit=limit
    )

    if json_output or yaml_output:
        data = [
            {
                "task_id": t.task_id,
                "title": t.title,
                "plan_id": t.plan_id,
                "score": t.score,
                "priority": t.priority,
                "acceptable_models": t.acceptable_models,
                "unblocking_count": t.unblocking_count,
                "declared_files": t.declared_files,
            }
            for t in ranked
        ]
        _emit(data, yaml_output)
        return

    table = Table(title="Recommended Next Tasks")
    table.add_column("Task ID", style="cyan", no_wrap=True)
    table.add_column("Title")
    table.add_column("Plan", style="magenta", no_wrap=True)
    table.add_column("Score", justify="right", style="green")
    table.add_column("Priority", justify="right")
    table.add_column("Models")
    for t in ranked:
        table.add_row(
            escape(t.task_id),
            escape(t.title),
            escape(t.plan_id or "-"),
            f"{t.score:.2f}",
            str(t.priority),
            ", ".join(t.acceptable_models),
        )
    print(table)


@app.command("render")
def render(
    qualified_ids: Annotated[
        list[str], typer.Argument(help="Qualified node path(s) (e.g. AUTH-USER-LOGIN)")
    ],
    view: Annotated[
        RenderView, typer.Option("--view", "-v", help="View projection: summary, subagent, or full")
    ] = RenderView.FULL,
    recursive: Annotated[
        bool,
        typer.Option(
            "--recursive",
            "-r",
            help="Also render every child, depth-first (a spec's plans and their tasks)",
        ),
    ] = False,
    archived: Annotated[
        bool, typer.Option("--archived", help="Render from the archived specs")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print nodes as markdown: full, summary, or the subagent brief."""
    root = _get_root(path)
    container = _get_container(root)
    renderer = (
        MarkdownRenderer(archived_repo(root)) if archived else container.get(MarkdownRenderer)
    )
    outputs = []
    for qualified_id in qualified_ids:
        qp = QualifiedPath.parse(qualified_id)
        if recursive and qp.section_key:
            _stderr.print(
                "[red]--recursive renders a node, not one of its sections; "
                "drop the `:section` part[/red]"
            )
            raise typer.Exit(code=1)
        try:
            outputs.append(
                renderer.render_recursive(qp.node_id, view=view)
                if recursive
                else renderer.render(qp.node_id, view=view)
            )
        except ValueError as exc:
            _stderr.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=1) from exc
    sys.stdout.write("\n\n---\n\n".join(outputs) + "\n")


def _refuse_import(source: str, reason: str) -> NoReturn:
    _stderr.print(f"[red]{escape(f'{REFUSED}{source}: {reason.removeprefix(REFUSED)}')}[/red]")
    raise typer.Exit(code=1)


class _RefusingImporter:
    """A refused import prints why and exits 1 instead of a traceback."""

    def __init__(self, importer: BulkImporter, source: str) -> None:
        self._importer = importer
        self._source = source

    def import_dict(self, data: Any, *, restoring: bool = False, move: bool = False) -> Imported:
        if not isinstance(data, dict):
            _refuse_import(self._source, "the document is not a mapping")
        try:
            return self._importer.import_dict(data, restoring=restoring, move=move)
        except ValueError as exc:
            _refuse_import(self._source, str(exc))
        except (KeyError, TypeError, AttributeError) as exc:
            _refuse_import(self._source, f"malformed document ({type(exc).__name__}: {exc})")


def _dispatch_targets(text: str, root: Path) -> str:
    # str.format would choke on the guide's own literal braces (a code span like `{...}`), so
    # only these known `{{token}}` spots are substituted.
    values = {k: r.value for k, r in ConfigStore(root).effective().items()}
    for token in ("slots", "max_strong", "wave_size"):
        text = text.replace(f"{{{{{token}}}}}", str(values[f"dispatch.{token}"]))
    return text


def _guide_topics() -> dict[str, str]:
    """Built-in topic -> one-line description (the first sentence after the title)."""
    from importlib.resources import files

    topics: dict[str, str] = {}
    for entry in sorted(files("taskmanager").joinpath("guides").iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".md"):
            lines = [ln.strip() for ln in entry.read_text(encoding="utf-8").splitlines()]
            body = next((ln for ln in lines[1:] if ln), "")
            topics[entry.name[: -len(".md")]] = body.split(". ")[0].rstrip(".")
    return topics


def _codegraph_sections() -> dict[str, str]:
    """Heading -> body of each `## <heading>` section of the codegraph guide."""
    from importlib.resources import files

    text = files("taskmanager").joinpath("guides/codegraph.md").read_text(encoding="utf-8")
    parts = re.split(r"^## (\w+)\n", text, flags=re.MULTILINE)[1:]
    return {name: body.strip() for name, body in zip(parts[::2], parts[1::2], strict=True)}


def _codegraph_blocks() -> dict[str, str]:
    """Role -> the codegraph block `tm guide <role>` appends: the general section, then the role's."""
    sections = _codegraph_sections()
    general = sections.pop("general")
    return {role: f"{general}\n\n{body}" for role, body in sections.items()}


@app.command("guide")
def guide(
    topic: Annotated[str | None, typer.Argument(help="Topic; omit to list them")] = None,
    builtin_only: Annotated[
        bool, typer.Option("--builtin", help="Only the guidance shipped with tm")
    ] = False,
    project_only: Annotated[
        bool, typer.Option("--project", help="Only this project's addendum")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """How to work with tm, by role. Built-in guidance first, then the project's addendum.

    The addendum is the section named after the topic on the node `guide`
    (`tm section set guide:<topic> --file ...`), so a project's conventions live and version with
    its tasks. With the codegraph CLI on PATH, implement, fix, review and plan also carry how to
    use it, between the two; `tm guide codegraph` prints that usage alone.
    """
    from importlib.resources import files

    topics = _guide_topics()
    try:
        overlay_repo: NodeRepository | None = _get_container(_get_root(path)).get(NodeRepository)
    except typer.BadParameter:
        overlay_repo = None
    if topic is None:
        overlay_keys = (
            {sec.section_key for sec in overlay_repo.get_all_sections(GUIDE_NODE)}
            if overlay_repo
            else set()
        )
        for name, blurb in topics.items():
            marker = " (+ project addendum)" if name in overlay_keys else ""
            sys.stdout.write(f"{name}: {blurb}{marker}\n")
        for name in sorted(overlay_keys - set(topics)):
            sys.stdout.write(f"{name}: (project topic)\n")
        return
    overlay = overlay_repo.get_section(GUIDE_NODE, topic) if overlay_repo else None
    if topic not in topics and overlay is None:
        raise typer.BadParameter(f"no guide '{topic}'; topics: {', '.join(topics)}")
    parts: list[str] = []
    if topic in topics and not project_only:
        if topic == "codegraph":
            text = _codegraph_sections()["general"]
        else:
            text = files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8")
        if topic == "dispatch":
            text = _dispatch_targets(text, _get_root(path, must_exist=False))
        parts.append(text)
        block = _codegraph_blocks().get(topic)
        if block is not None and shutil.which("codegraph") is not None:
            parts.append(block)
    if overlay is not None and not builtin_only:
        parts.append(overlay.content)
    sys.stdout.write("\n\n---\n\n".join(p.rstrip("\n") for p in parts) + "\n")


def _export_node(node_repo: NodeRepository, node: Node, supersedes: list[str]) -> dict[str, Any]:
    return {
        "id": node.id,
        "kind": node.kind.value,
        "title": node.title,
        "status": node.status.value,
        "priority": node.priority,
        "ordinal": node.ordinal,
        "target_repo": node.target_repo,
        "acceptable_models": node.acceptable_models,
        "frontmatter": node.frontmatter,
        "review": node.review,
        "fix": node.fix,
        "merge": node.merge.value,
        "requires": node.requires,
        "land_order": node.land_order,
        "branch": node.branch,
        "outcome": node.outcome.value if node.outcome else None,
        "verdict": node.verdict,
        "fix_for": node.fix_for.value if node.fix_for else None,
        "review_cycles": node.review_cycles,
        "merge_attempts": node.merge_attempts,
        "step_failures": node.step_failures,
        "on_target": node.on_target,
        "investigations": node.investigations,
        "resume_at": node.resume_at.value if node.resume_at else None,
        "depends_on": sorted(node_repo.get_dependencies(node.id)),
        "supersedes": supersedes,
        "conditions": [
            {"needs": c.needs, "command": c.command, "stage": c.stage.value}
            for c in node_repo.get_conditions(node.id)
        ],
        "sections": [
            {"key": s.section_key, "ordinal": s.ordinal, "header": s.header, "content": s.content}
            for s in node_repo.get_all_sections(node.id)
        ],
        "verifications": [
            {
                "type": v.verification_type.value,
                "target_path": v.target_path,
                "expected_pattern": v.expected_pattern,
                "codegraph_query_json": v.codegraph_query_json,
            }
            for v in node_repo.get_verifications(node.id)
        ],
        "findings": [
            f.model_dump(mode="json", exclude={"node_id"}) for f in node_repo.get_findings(node.id)
        ],
        "checks": [
            c.model_dump(mode="json", exclude={"node_id"}) for c in node_repo.get_checks(node.id)
        ],
        "notes": [
            n.model_dump(mode="json", exclude={"node_id"}) for n in node_repo.get_notes(node.id)
        ],
    }


def _export_file_name(node_id: str, prefix: str = "") -> str:
    # Percent-encoding is injective and leaves no separator, so a stored id of any shape names
    # a file inside the export directory and two ids never share one.
    return f"{prefix}{quote(node_id, safe='')}.json"


@app.command("export")
def export_cmd(
    directory: Path,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write the whole database as importable JSON: one file per plan and one per spec.

    The only timestamp is a COMPLETED node's `completed_at`, so two exports of the same state are
    byte-identical: commit the directory and its history is a diff of what changed.
    `tm restore <dir>` rebuilds a database from it.
    """
    root = _get_root(path)
    container = _get_container(root)
    node_repo = container.get(NodeRepository)

    documents: dict[str, dict[str, Any]] = {}

    def dump(name: str, doc: dict[str, Any]) -> None:
        documents[name] = doc

    with _user_errors():
        caps = Claims.open(root).caps
        settings = ConfigStore(root).document()
    superseded: dict[str, list[str]] = {}
    for new, old in node_repo.relations(RelationType.SUPERSEDES):
        superseded.setdefault(new, []).append(old)
    completed_at = completion_times(node_repo.list_nodes(), container.get(LedgerRepository))

    def entry(node: Node) -> dict[str, Any]:
        if node.status in IN_STEP:
            # An export holds only stable states and a lease never leaves its machine, so the
            # node is written as a blocked release would leave it; sensitivity and findings only
            # pick a next step, never where a release returns.
            released = advance(
                cycle_of(node, sensitive=False, findings=[]), Event.RELEASE_BLOCKED, caps
            )
            node = apply_cycle(node, released)
        doc = _export_node(node_repo, node, sorted(superseded.get(node.id, [])))
        if node.id in completed_at:
            doc["completed_at"] = to_db_timestamp(completed_at[node.id])
        return doc

    dump("_format.json", EXPORT_FORMAT)
    specs = {n.id: n for n in node_repo.list_nodes(kind=NodeKind.SPEC)}
    tasks = node_repo.list_nodes(kind=NodeKind.TASK)
    plans = node_repo.list_nodes(kind=NodeKind.PLAN)
    decisions = sorted(node_repo.list_nodes(kind=NodeKind.DECISION), key=lambda n: n.id)
    if decisions:
        dump("_decisions.json", {"decisions": [entry(d) for d in decisions]})
    for plan in plans:
        children = set(node_repo.get_children(plan.id))
        plan_doc = entry(plan)
        plan_doc["tasks"] = [entry(t) for t in tasks if t.id in children]
        owner = next((sid for sid in sorted(specs) if plan.id in node_repo.get_children(sid)), None)
        dump(
            _export_file_name(plan.id),
            {
                "spec": {"id": owner, "title": specs[owner].title} if owner else None,
                "plans": [plan_doc],
            },
        )
    for spec_id in sorted(specs):
        spec_doc: dict[str, Any] = {"spec": entry(specs[spec_id])}
        children = set(node_repo.get_children(spec_id))
        # Import accepts tasks straight under a spec, or under nothing; the archive keeps both.
        if spec_tasks := [entry(t) for t in tasks if t.id in children]:
            spec_doc["tasks"] = spec_tasks
        dump(_export_file_name(spec_id, prefix="_spec-"), spec_doc)
    parented = {c for n in [*specs.values(), *plans] for c in node_repo.get_children(n.id)}
    if lone := [entry(t) for t in tasks if t.id not in parented]:
        dump("_tasks.json", {"tasks": lone})
    if settings is not None:
        dump("_config.json", {k: v for k, v in settings.items() if k not in MACHINE_LOCAL_KEYS})

    directory.mkdir(parents=True, exist_ok=True)
    # Restore reads every *.json, so a file an earlier export wrote and this one no longer emits
    # would be imported as current state. Only a directory carrying the export marker is swept:
    # any other json in it belongs to someone else.
    if (directory / "_format.json").is_file():
        for stale in directory.glob("*.json"):
            stale.unlink()
    for name, doc in documents.items():
        (directory / name).write_text(
            json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    assets_src = root / ".taskmanager" / "assets"
    if assets_src.is_dir():
        assets_dst = directory / "assets"
        assets_dst.mkdir(parents=True, exist_ok=True)
        for f in sorted(assets_src.iterdir()):
            if f.is_file():
                (assets_dst / f.name).write_bytes(f.read_bytes())
    archive_copy = directory / ARCHIVE_FILE
    archive_copy.unlink(missing_ok=True)
    if archive_path(root).exists():
        # The WAL holds recent writes the file copy would otherwise miss.
        with closing(sqlite3.connect(archive_path(root))) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(archive_path(root), archive_copy)
    print(f"[green]Exported {len(plans)} plans and {len(specs)} specs to {directory}[/green]")


@app.command("restore")
def restore_cmd(
    directory: Path,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Rebuild a database from a `tm export` directory (into a root that may be new)."""
    import copy

    root = _get_root(path, must_exist=False)
    marker = directory / "_format.json"
    export_format = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else None
    if export_format not in READABLE_EXPORT_FORMATS:
        _stderr.print(
            f"[red]{escape(str(directory))} is a pre-lifecycle export: tm v0.2.0 is the last "
            "release that restores it. Re-import the ongoing work into this version with "
            "`tm import`.[/red]"
        )
        raise typer.Exit(code=1)
    settings_file = directory / "_config.json"
    files = [
        f
        for f in sorted(directory.glob("*.json"))
        if f.name not in ("_config.json", "_decisions.json", "_format.json")
    ]
    docs = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    decisions_file = directory / "_decisions.json"
    decisions_doc = (
        json.loads(decisions_file.read_text(encoding="utf-8")) if decisions_file.exists() else None
    )

    def nodes_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
        plans = doc.get("plans", [])
        return [
            *([doc["spec"]] if doc.get("spec") else []),
            *(n for p in plans for n in [p, *p.get("tasks", [])]),
            *doc.get("tasks", []),
        ]

    exported_nodes = [
        *(n for d in docs for n in nodes_of(d)),
        *(decisions_doc["decisions"] if decisions_doc else []),
    ]
    # As state migration 12 rewrites a stored estate, before anything validates them; the
    # command is the column the runner reads.
    commands = [
        (
            f"{node['id']} test_command {row['target_path']}",
            row,
            "expected_pattern" if row.get("expected_pattern") else "target_path",
        )
        for node in exported_nodes
        for row in node.get("verifications", [])
        if row.get("type") == VerificationType.TEST_COMMAND.value
    ]
    exported = (
        json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else None
    )
    stripped = rewrite_stored([(name, row[column]) for name, row, column in commands], exported)
    for (_, row, column), command in zip(commands, stripped.rows, strict=True):
        if command is not None:
            row[column] = command
    if stripped.document is not None:
        exported = stripped.document
    if exported is not None:
        store = ConfigStore(root)
        try:
            local = {k: v for k, v in (store.document() or {}).items() if k in MACHINE_LOCAL_KEYS}
            store.check_replacement(
                {k: v for k, v in exported.items() if k not in MACHINE_LOCAL_KEYS} | local
            )
        except ConfigError as exc:
            sys.stderr.write(f"{exc}; change it in {settings_file}\n")
            raise typer.Exit(code=1) from exc
    container = _get_container(root)
    container.get(DatabaseManager).init_all()
    if (directory / ARCHIVE_FILE).is_file():
        with _refusing():
            refuse_clashing_archive(root, directory / ARCHIVE_FILE)
    importer = _RefusingImporter(container.get(BulkImporter), str(directory))

    if not docs and decisions_doc is None and not (directory / ARCHIVE_FILE).is_file():
        _stderr.print(f"[red]No export files in {directory}[/red]")
        raise typer.Exit(code=1)

    if export_format in EXPORT_FORMATS_MERGE_MAIN:
        for node in exported_nodes:
            if node.get("merge") == "main":
                node["merge"] = Merge.SPEC.value
    claude_ids = export_format in EXPORT_FORMATS_CLAUDE_IDS
    if claude_ids:
        for node in exported_nodes:
            node["acceptable_models"], node["frontmatter"] = node_models_as_tiers(
                node.get("acceptable_models", []), node.get("frontmatter", {})
            )
    # Import has no completion time to store, so it is taken off each node here and recorded in
    # the ledger once the nodes exist, where the web's archive reads it.
    completed_at = {n["id"]: n.pop("completed_at") for n in exported_nodes if "completed_at" in n}
    # Documents depend on each other, so the first pass keeps only the edges a document can
    # satisfy by itself and the second adds the rest; decisions go in between so a task's
    # depends_on edge onto one resolves in the second pass, then specs go last so their full
    # data wins over the stub a plan's document carries.
    plan_docs = [d for d in docs if d.get("plans")]
    spec_docs = [d for d in docs if not d.get("plans")]

    # One transaction across every document: a refusal partway leaves the estate as it was, so
    # the restore can be run again once the export is fixed.
    with container.get(NodeRepository).transaction():
        for doc in [*plan_docs, *spec_docs]:
            first = copy.deepcopy(doc)
            own = {n["id"] for n in nodes_of(first)}
            for n in nodes_of(first):
                for edges in ("depends_on", "supersedes"):
                    n[edges] = [d for d in n.get(edges, []) if d in own]
            importer.import_dict(first, restoring=True)
        if decisions_doc is not None:
            importer.import_dict(decisions_doc, restoring=True)
        for doc in [*plan_docs, *spec_docs]:
            importer.import_dict(doc, restoring=True)
    assets_dir = directory / "assets"
    if assets_dir.is_dir():
        assets_dest = root / ".taskmanager" / "assets"
        assets_dest.mkdir(parents=True, exist_ok=True)
        for f in sorted(assets_dir.iterdir()):
            if f.is_file():
                (assets_dest / f.name).write_bytes(f.read_bytes())
    ledger = container.get(LedgerRepository)
    for node_id, at in sorted(completed_at.items()):
        ledger.append(
            LedgerEvent(
                actor_id="restore",
                command=LedgerCommand.RESTORE,
                target_id=node_id,
                payload={"to": Status.COMPLETED.value},
                timestamp=parse_db_datetime(at),
            )
        )
    if (directory / ARCHIVE_FILE).is_file():
        merge_archive(root, directory / ARCHIVE_FILE, claude_ids=claude_ids)
        with closing(sqlite3.connect(archive_path(root))) as conn, conn:
            archived = strip_rows(conn)
        stripped.lines += [f"archive.db {line}" for line in archived.lines]
        stripped.wrappers += archived.wrappers
    if exported is not None:
        with _user_errors():
            store = ConfigStore(root)
            local = {k: v for k, v in (store.document() or {}).items() if k in MACHINE_LOCAL_KEYS}
            store.replace(
                {k: v for k, v in exported.items() if k not in MACHINE_LOCAL_KEYS} | local
            )
            if claude_ids:
                store.claude_ids_as_tiers()
    # The export may hold no config, or one whose run_wrapper its rows' wrapper did not reach.
    with _user_errors():
        stripped.lines += ConfigStore(root).migrate_stored(stripped.wrappers)
    for line in stripped.lines:
        print(escape(line))
    specs = sum(1 for d in spec_docs if d.get("spec"))
    print(f"[green]Restored {len(plan_docs)} plans and {specs} specs into {root}[/green]")


def _config_store(root: Path) -> ConfigStore:
    """The store `tm config` writes through: moving a default branch is checked against every
    branch cut from it."""
    return ConfigStore(
        root,
        lambda before, after: (
            _get_container(root).get(Operations).check_default_branches(before, after)
        ),
    )


@config_app.command("list")
def config_list(
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Every key with its effective value and where it came from (flag, env, config, default)."""
    root = _get_root(path)
    with _user_errors():
        effective = ConfigStore(root).effective()
    if json_output or yaml_output:
        _emit(
            [{"key": k, "value": r.value, "source": r.source} for k, r in effective.items()],
            yaml_output,
        )
        return
    for key, resolved in effective.items():
        sys.stdout.write(f"{key} = {_config_text(resolved.value)}  ({resolved.source})\n")


def _config_text(value: Any) -> str:
    """A mapping or list prints as JSON, which a script parses; a Python repr parses nowhere."""
    if value is None:
        return ""
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


@config_app.command("get")
def config_get(
    key: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a key's effective value."""
    root = _get_root(path)
    with _user_errors():
        value = ConfigStore(root).resolve(key).value
    sys.stdout.write(f"{_config_text(value)}\n")


@config_app.command("set", context_settings={"ignore_unknown_options": True})
def config_set(
    key: str,
    value: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write a key to .taskmanager/config.yaml; dotted keys under repos merge."""
    root = _get_root(path)
    with _user_errors(), _refusing():
        _config_store(root).set(key, value)
    _record_ledger(_get_container(root), "config set", "config", payload={"key": key})
    print(f"[green]Set {escape(key)}[/green]")


@config_app.command("unset")
def config_unset(
    key: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove a key from .taskmanager/config.yaml, back to its default."""
    root = _get_root(path)
    with _user_errors(), _refusing():
        _config_store(root).unset(key)
    _record_ledger(_get_container(root), "config unset", "config", payload={"key": key})
    print(f"[green]Unset {escape(key)}[/green]")


@app.command("index")
def index_cmd(
    rebuild: Annotated[
        bool, typer.Option("--rebuild", help="Drop the vector table and embed everything again")
    ] = False,
    kind: Annotated[NodeKind | None, typer.Option("--kind", help="task, plan or spec only")] = None,
    show_status: Annotated[
        bool, typer.Option("--status", help="Print provider, size and staleness instead")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Embed each node's title and sections for `tm search`; unchanged text is skipped."""
    root = _get_root(path)
    engine = _get_container(root).get(SearchEngine)
    with _user_errors():
        if show_status:
            for key, value in engine.status().items():
                sys.stdout.write(f"{key}: {value}\n")
            return

        def progress(done: int, total: int) -> None:
            if done % 25 == 0 or done == total:
                sys.stdout.write(f"embedded {done}/{total}\n")

        report = engine.index([kind] if kind else [], rebuild, progress)
    print(
        f"[green]Indexed {report.embedded} items: {report.unchanged} unchanged, "
        f"{report.removed} removed[/green]"
    )


@app.command("search")
def search_cmd(
    query: Annotated[list[str], typer.Argument(help="Words to look for")],
    mode: Annotated[SearchMode, typer.Option("--mode", help="auto, fts, semantic or hybrid")] = (
        SearchMode.AUTO
    ),
    kind: Annotated[NodeKind | None, typer.Option("--kind", help="task, plan or spec")] = None,
    status: Annotated[
        Status | None, typer.Option("--status", help="Filter by stored status")
    ] = None,
    plan: Annotated[str | None, typer.Option("--plan", help="Only this plan and its tasks")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="Most results to print")] = 10,
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Find tasks, plans and specs by words (fts), by meaning (semantic) or both (hybrid)."""
    root = _get_root(path)
    engine = _get_container(root).get(SearchEngine)
    with _user_errors():
        hits, used = engine.run(" ".join(query), mode, [kind] if kind else [], status, plan, limit)
        stale = engine.stale_nodes() if used is not SearchMode.FTS else set()
    if stale:
        sys.stderr.write(f"warning: {len(stale)} nodes changed since `tm index`: run it\n")
    if json_output or yaml_output:
        _emit({"mode": used.value, "results": [h.as_dict() for h in hits]}, yaml_output)
        return
    for hit in hits:
        where = f" plan {hit.plan}" if hit.plan and hit.plan != hit.id else ""
        section = f" section {hit.section}" if hit.section else ""
        sys.stdout.write(
            f"{hit.id}  {hit.kind}  {hit.status}{where}{section}  {hit.score}\n"
            f"  {hit.title}\n  {hit.snippet}\n"
        )
    sys.stdout.write(f"{len(hits)} results, mode: {used.value}\n")


@app.command("root")
def root_cmd(path: Annotated[Path | None, typer.Option("--path", "-C")] = None) -> None:
    """Print the project root `tm` resolved (a `target_repo` is `<root>/<target_repo>`)."""
    sys.stdout.write(f"{_get_root(path)}\n")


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


_IMPORT_SUFFIXES = {
    ".yaml": ImportFormat.YAML,
    ".yml": ImportFormat.YAML,
    ".md": ImportFormat.MARKDOWN,
}


# The fences are whole lines, so a `---` inside a frontmatter value does not end the block.
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\n(?P<frontmatter>.*?)^---[ \t]*$(?:\n(?P<body>.*))?\Z", re.DOTALL | re.MULTILINE
)


def _parse_import(content: str, format: ImportFormat) -> Any:
    import yaml

    if format == ImportFormat.JSON:
        return json.loads(content)
    if format == ImportFormat.YAML:
        return yaml.safe_load(content)
    match = _FRONTMATTER.match(content)
    if not match:
        raise ValueError("a markdown import needs a `---` frontmatter block")
    if (match["body"] or "").strip():
        raise ValueError(
            "a markdown import reads only the frontmatter block; put the text below it in a "
            "section of the document"
        )
    return yaml.safe_load(match["frontmatter"])


@app.command("import")
def import_cmd(
    format: Annotated[
        ImportFormat | None,
        typer.Option(
            "--format",
            help="json, yaml or markdown (default: from the file's suffix, else json)",
        ),
    ] = None,
    file: Annotated[
        Path | None, typer.Option("--file", "-f", help="File to import (defaults to stdin)")
    ] = None,
    move: Annotated[
        bool,
        typer.Option(
            "--move", help="Re-parent each unclaimed task or plan listed under another parent"
        ),
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create or update specs, plans, tasks and decisions from one document; all or nothing."""
    import yaml

    root = _get_root(path)
    container = _get_container(root)
    source = str(file) if file else "stdin"
    fmt = (
        format or (_IMPORT_SUFFIXES.get(file.suffix.lower()) if file else None) or ImportFormat.JSON
    )
    try:
        content = file.read_text(encoding="utf-8") if file else sys.stdin.read()
        data = _parse_import(content, fmt)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        _refuse_import(source, str(exc))
    imported = _RefusingImporter(container.get(BulkImporter), source).import_dict(data, move=move)

    _record_ledger(
        container,
        command=LedgerCommand.IMPORT,
        payload={"format": fmt.value, "file": source},
    )
    print(f"[green]Imported {escape(source)}[/green]")
    sys.stdout.write(f"created: {', '.join(imported.created) or '-'}\n")
    sys.stdout.write(f"updated: {', '.join(imported.updated) or '-'}\n")
    snapshot = container.get(SnapshotBuilder).build()
    touched = [*imported.created, *imported.updated]
    for shape in spec_shapes(snapshot, touched):
        levels = ", ".join(str(n) for n in shape.ready_per_level)
        sys.stdout.write(f"shape {shape.spec}: depth {shape.depth}; ready per level: {levels}\n")
    for edge in cross_plan_edges(snapshot, touched):
        sys.stdout.write(
            f"crosses plans: {edge.owner} waits on all of {edge.plan} through {edge.through}\n"
        )


@audit_app.command("list")
def audit_list(
    target: Annotated[str | None, typer.Option("--target", help="Filter by target ID")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Limit results")] = 50,
    json_output: Annotated[bool, _JSON_OPTION] = False,
    yaml_output: Annotated[bool, _YAML_OPTION] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print the latest ledger events, newest first."""
    root = _get_root(path)
    container = _get_container(root)
    ledger_repo = container.get(LedgerRepository)
    events = ledger_repo.list_events(target_id=target, limit=limit)
    if json_output or yaml_output:
        _emit([e.model_dump(mode="json") for e in events], yaml_output)
        return

    table = Table(title="Audit Ledger Events")
    table.add_column("ID", justify="right")
    table.add_column("Timestamp")
    table.add_column("Actor", style="cyan")
    table.add_column("Command")
    table.add_column("Target ID", style="magenta")
    for e in events:
        table.add_row(
            str(e.id or "-"),
            str(e.timestamp),
            escape(e.actor_id),
            escape(e.command),
            escape(e.target_id or "-"),
        )
    print(table)


def _find_available_port(host: str, starting_port: int, max_attempts: int = 20) -> int:
    import socket

    # The family uvicorn binds `host` with, so the probe opens the socket uvicorn will.
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for p in range(starting_port, starting_port + max_attempts):
        with socket.socket(family, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, p))
                return p
            except OSError:
                continue
    raise RuntimeError(
        f"Could not find an available port in range {starting_port}..{starting_port + max_attempts}"
    )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# The server answers only after its first estate build, which a large estate takes seconds over.
_WEB_READY_SECONDS = 60.0
_WEB_STOP_SECONDS = 5.0
_WEB_LOG_TAIL = 20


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


def _web_restart_command(url: str, root: Path) -> str:
    # `tm web`'s defaults serve loopback and open a browser; a restart serves where this one did,
    # and the panel already open reconnects by itself.
    served = urlsplit(url)
    host = str(served.hostname)
    expose = "" if _is_loopback(host) else " --expose"
    return f"tm web --bg --host {host} --port {served.port}{expose} --no-open -C {root}"


def _checked_web_root(host: str, path: Path | None, expose: bool) -> Path:
    # The Host pin stops a browser, not a script: any client that reaches the port can send
    # `Host: localhost` and then add and run a verification command.
    if not expose and not _is_loopback(host):
        _stderr.print(
            f"[red]--host {escape(host)} serves the estate with no authentication: any machine "
            "that reaches it can read every node and run commands through its verifications. "
            "Pass --expose to serve it anyway.[/red]"
        )
        raise typer.Exit(code=1)

    root = _get_root(path)
    _refuse_pre_lifecycle(root)
    db_mgr = DatabaseManager(root / ".taskmanager")
    if not db_mgr.is_initialized():
        _stderr.print(
            f"[red]Error:[/red] TaskManager is not initialized in {root}. Run 'tm init' first."
        )
        raise typer.Exit(code=1)
    return root


def _open_browser_soon(url: str) -> None:
    import threading
    import webbrowser

    def _open() -> None:
        time.sleep(0.6)
        webbrowser.open(url)

    threading.Thread(target=_open, daemon=True).start()


def _run_web_server(
    host: str, port: int, open_browser: bool, path: Path | None, expose: bool
) -> None:
    import uvicorn

    from taskmanager.web.app import create_app

    root = _checked_web_root(host, path, expose)

    actual_port = _find_available_port(host, port)
    if actual_port != port:
        print(f"[yellow]Port {port} in use, auto-switched to port {actual_port}[/yellow]")

    netloc = f"[{host}]:{actual_port}" if ":" in host else f"{host}:{actual_port}"
    server_url = f"http://{netloc}"
    print(
        "[green]Starting TaskManager Web Visualizer at[/green] "
        f"[bold cyan]{escape(server_url)}[/bold cyan]"
    )
    print(f"[dim]Live WebSocket connected at ws://{escape(netloc)}/ws[/dim]")

    if open_browser:
        _open_browser_soon(server_url)

    fastapi_app = create_app(root, host=host, port=actual_port)
    _web_record(root).write_text(
        json.dumps({"pid": os.getpid(), "url": server_url, "started": _process_start(os.getpid())})
    )
    try:
        uvicorn.run(fastapi_app, host=host, port=actual_port, log_level="warning")
    finally:
        record = _read_web_record(root)
        if record is not None and record["pid"] == os.getpid():
            _web_record(root).unlink(missing_ok=True)


def _web_child_command(host: str, port: int, root: Path, expose: bool) -> list[str]:
    return [
        sys.executable,
        "-c",
        "from taskmanager.cli.main import main; main()",
        "web",
        "--host",
        host,
        "--port",
        str(port),
        "-C",
        str(root),
        "--no-open",
        *(["--expose"] if expose else []),
    ]


def _web_answers(url: str) -> bool:
    import httpx

    try:
        return httpx.get(url + "/", timeout=1.0).status_code == 200
    except httpx.HTTPError:
        return False


def _start_web_background(
    root: Path, command: list[str], clock: Clock | None = None
) -> dict[str, Any]:
    clock = clock or SystemClock()
    log = root / ".taskmanager" / "web.log"
    with log.open("ab") as log_file:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )
    deadline = clock.now() + timedelta(seconds=_WEB_READY_SECONDS)
    while child.poll() is None and clock.now() < deadline:
        record = _read_web_record(root)
        if record is not None and record["pid"] == child.pid and _web_answers(record["url"]):
            return record
        clock.sleep(0.2)
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=_WEB_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    tail = log.read_text(errors="replace").splitlines()[-_WEB_LOG_TAIL:]
    _stderr.print(escape("\n".join(tail)))
    _stderr.print(f"[red]Error:[/red] the web server did not become ready; see {escape(str(log))}")
    raise typer.Exit(code=1)


@web_app.callback(invoke_without_command=True)
def web_callback(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Host address")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Starting port number")] = 6701,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Auto-open browser")
    ] = True,
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
    expose: Annotated[
        bool, typer.Option("--expose", help="Allow a --host other than loopback")
    ] = False,
    background: Annotated[
        bool,
        typer.Option("--bg", "--background", help="Serve from a detached process and return"),
    ] = False,
) -> None:
    """Interactive web visualizer and dashboard."""
    if ctx.invoked_subcommand is not None:
        return
    if not background:
        _run_web_server(host=host, port=port, open_browser=open_browser, path=path, expose=expose)
        return
    root = _checked_web_root(host, path, expose)
    record = _live_web_record(root)
    if record is None:
        record = _start_web_background(root, _web_child_command(host, port, root, expose))
    print(
        f"[green]TaskManager Web Visualizer at[/green] [bold cyan]{escape(record['url'])}[/bold cyan]"
    )
    print(f"pid {record['pid']}, log {escape(str(root / '.taskmanager' / 'web.log'))}")
    if open_browser:
        _open_browser_soon(record["url"])
        time.sleep(1.0)


@web_app.command("stop")
def web_stop(
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Stop the background web server."""
    root = _get_root(path)
    record = _live_web_record(root)
    if record is None:
        _web_record(root).unlink(missing_ok=True)
        print("No background web server is running.")
        return
    pid = record["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + _WEB_STOP_SECONDS
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_alive(pid):
        _stderr.print(f"[red]Error:[/red] pid {pid} is still running after {_WEB_STOP_SECONDS:g} s")
        raise typer.Exit(code=1)
    _web_record(root).unlink(missing_ok=True)
    print(f"Stopped the web server at {escape(record['url'])} (pid {pid}).")


@web_app.command("export")
def web_export(
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Output static HTML file path")
    ] = Path("spec-dashboard.html"),
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Export standalone self-contained static HTML visualizer."""
    from taskmanager.web.static_export import export_static_html

    root = _get_root(path, must_exist=False)
    _refuse_pre_lifecycle(root)
    db_mgr = DatabaseManager(root / ".taskmanager")
    if not db_mgr.is_initialized():
        _stderr.print(
            f"[red]Error:[/red] TaskManager is not initialized in {root}. Run 'tm init' first."
        )
        raise typer.Exit(code=1)

    exported = export_static_html(root, output)
    print(
        f"[green]Exported static HTML visualizer to[/green] [bold cyan]{exported.resolve()}[/bold cyan]"
    )


@db_app.command("migrate")
def db_migrate(
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Copy .taskmanager/state.db to .taskmanager/state.db.schema<n>.bak with SQLite's backup
    API, then migrate it from schema <n> to the schema this tm reads; archive.db likewise.
    Crossing schema 10 rewrites the Claude ids in config.yaml's models.* into tiers too; crossing
    schema 12 takes each `timeout` and `systemd-run` out of the stored rows and gate commands,
    clamps the stored limits, and sets run_wrapper to the first wrapper taken out. Live leases are
    kept; a land or sync job still running refuses it with nothing written."""
    root = _get_root(path)
    _refuse_pre_lifecycle(root)
    db = DatabaseManager(root / ".taskmanager")
    config = ConfigStore(root)
    with _user_errors():
        # Before the migration: a config.yaml it cannot rewrite refuses it with nothing changed.
        config.check_migrated()
    rewritten: list[str] = []
    stripped: list[str] = []

    def rewrite_config(found: int) -> None:
        # After every step and before they commit, so a step that fails leaves the file as it
        # was, and a write that fails leaves the rerun to do it. Schema 12's first: the
        # model's read below refuses a limit it has not clamped yet.
        if found < 12:
            stripped.extend(config.migrate_stored(db.wrappers))
        # Only across schema 10, when the nodes' ids turn into tiers: a Claude id set since is a
        # pin.
        if found < 10:
            rewritten.extend(config.claude_ids_as_tiers())

    try:
        found = db.migrate_state(before_commit=rewrite_config)
    except StateNotInitialized:
        _stderr.print(
            f"[red]Error:[/red] TaskManager is not initialized in {root}. Run 'tm init' first."
        )
        raise typer.Exit(code=1) from None
    except JobsRunning as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None
    if found is None:
        print(f"state.db is current at schema {STATE_SCHEMA_VERSION}: nothing to migrate")
    else:
        print(
            f"[green]Migrated state.db from schema {found} to {STATE_SCHEMA_VERSION}[/green]; "
            f"the schema-{found} copy is {escape(str(db.state_backup(found)))}"
        )
    for line in [*db.migrated, *stripped]:
        print(escape(line))
    if rewritten:
        print(f"Rewrote {', '.join(rewritten)} in config.yaml from Claude ids into tiers")
    if found is not None:
        kept = db.live_leases()
        if len(kept) == 1:
            print(f"Kept the lease of {escape(kept[0])}: its step closes with this tm")
        elif kept:
            print(f"Kept the leases of {escape(', '.join(kept))}: their steps close with this tm")
        # A server older than this release cannot stop itself on a schema it does not read.
        web = _live_web_record(root)
        if web is not None:
            print(
                f"tm web (pid {web['pid']}) may still run the code it started with: "
                f"`tm web stop -C {root}`, then `{_web_restart_command(web['url'], root)}`"
            )
    if not archive_path(root).exists():
        return
    # archive.db holds the state schema too, and reading it refuses any other version.
    archive = DatabaseManager(root / ".taskmanager")
    archive.state_db = archive_path(root)
    archive_stripped: list[str] = []

    def keep_archive_wrapper(found: int) -> None:
        # An archived row's wrapper lands in run_wrapper too while state.db's rows left it unset.
        if found < 12:
            archive_stripped.extend(config.migrate_stored(archive.wrappers))

    # Only state.db's jobs run: archive.db's rows are history, whatever their state reads.
    archived = archive.migrate_state(keep_archive_wrapper, jobs_hold=False)
    if archived is not None:
        print(
            f"[green]Migrated archive.db from schema {archived} to {STATE_SCHEMA_VERSION}"
            f"[/green]; the schema-{archived} copy is "
            f"{escape(str(archive.state_backup(archived)))}"
        )
    for line in archive.migrated:
        print(f"archive.db {escape(line)}")
    for line in archive_stripped:
        print(escape(line))


def main() -> None:
    """The console entry: a state.db at another schema than this tm's can surface from whichever
    command opens it first, so it is refused here, once, as its message and exit 1."""
    try:
        app()
    except (StateSchemaTooNew, StateSchemaTooOld) as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
