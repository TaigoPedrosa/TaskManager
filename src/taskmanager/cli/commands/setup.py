import dataclasses
import subprocess
import sys
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import app, db_app, harness_app
from taskmanager.cli.common import (
    _claims,
    _config_store,
    _emit,
    _get_container,
    _get_root,
    _is_loopback,
    _live_web_record,
    _record_ledger,
    _refuse_pre_lifecycle,
    _refusing,
    _stderr,
    _user_errors,
)
from taskmanager.core.enums import LedgerCommand
from taskmanager.db.connection import DatabaseManager, JobsRunning, StateNotInitialized
from taskmanager.db.graph_reader import read_graph
from taskmanager.db.schema import REGISTRY_SENTINEL
from taskmanager.engine import doctor, harnesses, setup, stores
from taskmanager.engine.config import TIERS, ConfigStore
from taskmanager.engine.rows import refused_rows
from taskmanager.engine.stores import Store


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


@app.command("root")
def root_cmd(path: Annotated[Path | None, typer.Option("--path", "-C")] = None) -> None:
    """Print the project root `tm` resolved (a `target_repo` is `<root>/<target_repo>`)."""
    sys.stdout.write(f"{_get_root(path)}\n")


def _web_restart_command(url: str, root: Path) -> str:
    # `tm web`'s defaults serve loopback and open a browser; a restart serves where this one did,
    # and the panel already open reconnects by itself.
    served = urlsplit(url)
    host = str(served.hostname)
    expose = "" if _is_loopback(host) else " --expose"
    return f"tm web --bg --host {host} --port {served.port}{expose} --no-open -C {root}"


def _migrated_line(name: str, found: int, db: DatabaseManager) -> str:
    since = "" if found == REGISTRY_SENTINEL else f" from schema {found}"
    return (
        f"[green]Migrated {name}{since}[/green]; the copy from before is {escape(str(db.backup))}"
    )


def _step_lines(name: str, db: DatabaseManager) -> list[str]:
    return [f"{name} took the state step {step}" for step in db.applied]


@db_app.command("migrate")
def db_migrate(
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Copy .taskmanager/state.db to .taskmanager/state.db.schema<mark>.bak with SQLite's backup
    API, <mark> being the schema a pre-registry estate is at or the last state step a registry
    estate holds. Then take a pre-registry estate through the schema chain to v0.3.30's and
    apply every named state step it lacks, each in its own transaction, printing one line per
    step; archive.db and deleted.db likewise.
    Crossing schema 10 rewrites the Claude ids in config.yaml's models.* into tiers too; crossing
    schema 12 takes each `timeout` and `systemd-run` out of the stored rows and gate commands,
    clamps the stored limits, raises verify_timeout to the largest timeout taken out of a
    state.db row, naming each row still above it, and sets run_wrapper to the first wrapper taken
    out. Every run lists each test_command row of an open node that breaks the row rule. Live
    leases are kept, save that of a node whose code is merged with a review or fix still owed,
    which moves to DONE with an `owed:` line on its :merge, and that of a plan or spec whose
    merge was claimed before its first review and has not finished, which goes back to where
    that merge was claimed from, its merge jobs ended, so its review runs before it merges; every
    run then raises decision-owed-review-<node> for each `owed:` line that has no decision yet. A
    merge or sync job still running refuses it with nothing written."""
    root = _get_root(path)
    _refuse_pre_lifecycle(root)
    config = ConfigStore(root)
    _migrate_hot(root, DatabaseManager(root / ".taskmanager"), config)
    for store in stores.COLD:
        if stores.path(root, store).exists():
            _migrate_cold(root, store, config)
    _raise_owed_reviews(root)


def raise_owed(root: Path) -> list[str]:
    """The owner's decision on each node merged with a review or fix still owed that has none
    yet; the ids raised."""
    claims = _claims(root)
    with _refusing():
        return claims.ops.raise_owed_reviews(claims.recorded_squashes)


def _raise_owed_reviews(root: Path) -> None:
    # After every step has committed, and on every run, so one that stopped before raising them
    # all raises the rest.
    for decision_id in raise_owed(root):
        print(f"Raised {escape(decision_id)}: its node is merged with a review or fix still owed")


def _migrate_hot(root: Path, db: DatabaseManager, config: ConfigStore) -> None:
    with _user_errors():
        # Before the migration: a config.yaml it cannot rewrite refuses it with nothing changed.
        config.check_migrated()
    rewritten: list[str] = []
    stripped: list[str] = []

    def rewrite_config(found: int) -> None:
        # After the frozen chain and before it commits, so a schema in it that fails leaves the
        # file as it was, and a write that fails leaves the rerun to do it. The named steps commit
        # later, one by one, and rewrite nothing here. Schema 12's first: the model's read below
        # refuses a limit it has not clamped yet.
        if found < 12:
            stripped.extend(config.migrate_stored(db.wrappers, db.row_timeouts))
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
    # After the state commit, so a refused migration leaves config.yaml as it was; a failed write
    # leaves the rerun to do it. Before the model reads the file, which refuses the old key.
    with _user_errors():
        hooks_renamed = config.hooks_as_merge()
    if found is None:
        print("state.db holds every state step: nothing to migrate")
    else:
        print(_migrated_line("state.db", found, db))
    try:
        refused = refused_rows(read_graph(db))
    finally:
        # The read leaves a WAL beside state.db until its connections close.
        db.close()
    for line in [*_step_lines("state.db", db), *db.migrated, *stripped, *refused]:
        print(escape(line))
    if rewritten:
        print(f"Rewrote {', '.join(rewritten)} in config.yaml from Claude ids into tiers")
    if hooks_renamed:
        print(
            "Rewrote after_land as after_merge in config.yaml; "
            "the copy from before is config.yaml.bak"
        )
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


def _migrate_cold(root: Path, store: Store, config: ConfigStore) -> None:
    # A cold store holds the state schema too, and reading it refuses any other version.
    with DatabaseManager(root / ".taskmanager") as cold:
        _migrate_cold_db(root, store, cold, config)


def _migrate_cold_db(root: Path, store: Store, cold: DatabaseManager, config: ConfigStore) -> None:
    cold.state_db = stores.path(root, store)
    cold_stripped: list[str] = []

    def keep_cold_wrapper(found: int) -> None:
        # A cold row's wrapper lands in run_wrapper too while state.db's rows left it unset; its
        # timeout does not raise verify_timeout, since a cold row never runs.
        if found < 12:
            cold_stripped.extend(config.migrate_stored(cold.wrappers))

    # Only state.db's jobs run: a cold store's rows are history, whatever their state reads.
    migrated = cold.migrate_state(keep_cold_wrapper, jobs_hold=False)
    if migrated is not None:
        print(_migrated_line(store.file, migrated, cold))
    for line in _step_lines(store.file, cold):
        print(escape(line))
    for line in cold.migrated:
        print(f"{store.file} {escape(line)}")
    for line in cold_stripped:
        print(escape(line))
