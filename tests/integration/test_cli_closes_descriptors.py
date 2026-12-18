"""A `tm` command, a job runner and each single-call opener leave no connection open under the
estate once they return; the cyclic collector is off so a connection nothing closed stays open."""

import gc
import json
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from support.owned import owned_args
from typer.testing import CliRunner

from integration.flow_estate import copied
from taskmanager.cli.commands import setup
from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.di.container import TaskManagerProvider, create_container
from taskmanager.engine import archive, command, conditions, doctor, gates, stores
from taskmanager.engine import merge as merge_runner
from taskmanager.engine.archive import archived_repo
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError
from taskmanager.engine.stores import Store

runner = CliRunner()
NODE = "S1-P1-a"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def build(root: Path) -> None:
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    assert tm(root, "task", "update", NODE, "--repo", "core").exit_code == 0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("cli-closes-descriptors", build, tmp_path / "estate")


def held(root: Path) -> dict[int, str]:
    found = {}
    base = str(root.resolve())
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{name}").removesuffix(" (deleted)")
        except OSError:
            continue
        if target.startswith(f"{base}/"):
            found[int(name)] = target
    return found


@contextmanager
def leaving_nothing_open(root: Path) -> Generator[None]:
    before = held(root)
    gc.collect()
    gc.disable()
    try:
        yield
        left = {fd: t for fd, t in held(root).items() if before.get(fd) != t}
        assert not left, f"descriptors left open: {sorted(left.values())}"
    finally:
        gc.enable()


def import_file(root: Path) -> Path:
    file = root / "doc.json"
    file.write_text(
        json.dumps(
            {
                "spec": {"id": "IMP", "title": "I"},
                "plans": [{"id": "IMP-P", "title": "P", "tasks": []}],
            }
        ),
        encoding="utf-8",
    )
    return file


def test_each_cli_command_leaves_no_connection_open(root: Path) -> None:
    file = import_file(root)
    steps = [
        ("task", "list"),
        ("import", "--file", str(file)),
        ("spec", "archive", "IMP"),
        ("spec", "list", "--archived"),
        ("render", "IMP", "--archived"),
        ("export", str(root / "out")),
        ("db", "migrate"),
        ("task", "start", NODE, "--agent", "a1", "--session", "s1"),
    ]
    for args in steps:
        with leaving_nothing_open(root):
            res = tm(root, *args)
        # An unfinished spec is refused its archiving, and a hot one is not in the archive, each
        # after the opener ran.
        refused = args[:2] == ("spec", "archive") or "--archived" in args and args[0] == "render"
        assert res.exit_code == (1 if refused else 0), (args, res.output)


def test_a_command_that_refuses_still_leaves_no_connection_open(root: Path) -> None:
    with leaving_nothing_open(root):
        assert tm(root, "task", "get", "NOPE").exit_code != 0


def make_job(root: Path, kind: JobKind) -> str:
    container = create_container(root)
    try:
        job = container.get(JobRepository).create(
            Job(kind=kind, node_id=NODE, repo="core", target="main", state=JobState.SUCCEEDED)
        )
        return job.id
    finally:
        container.close()


def test_the_landing_job_runner_leaves_no_connection_open(root: Path) -> None:
    job_id = make_job(root, JobKind.MERGE)
    with leaving_nothing_open(root):
        assert merge_runner.main(["run", job_id, "--root", str(root)]) == 0


def test_the_command_job_runner_leaves_no_connection_open(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = make_job(root, JobKind.COMMAND)
    monkeypatch.setattr(sys, "argv", ["command"])
    with leaving_nothing_open(root):
        assert command.main(["run", job_id, "--root", str(root)]) == 0


def test_each_single_call_opener_closes_the_manager_it_made(root: Path) -> None:
    with leaving_nothing_open(root):
        archive.archive_blockers(root, "S1")
        stores.copy(root, "S1", Store.hot, Store.archive)
        archive.unarchive_spec(root, "S1")
        with pytest.raises(OperationError, match="cannot be archived"):
            archive.archive_spec(root, "S1")
        archive.unarchive_spec(root, "S1")
        archive.archive_due(root, datetime.now(tz=UTC))
        archive.refuse_clashing_archive(root, archive.archive_path(root))
        doctor.facts(root)
        assert conditions.main(
            ["branch-lock", "--root", str(root), "--repo", "core", "--branch", "main"]
        ) in (0, 1)
        gate_args = ["--root", str(root), "--repo", "core", "--sha", "0" * 40]
        assert gates.main(["red-target", *gate_args, "--template-hash", "x", "--local"]) in (0, 1)


def test_a_pre_lifecycle_check_closes_its_manager(root: Path) -> None:
    with leaving_nothing_open(root), pytest.raises(ValueError, match="no pre-lifecycle estate"):
        DatabaseManager.archive_pre_lifecycle(root)


def test_a_database_manager_closes_its_connections_on_exit_and_when_the_block_raises(
    root: Path,
) -> None:
    with leaving_nothing_open(root):
        with DatabaseManager(root / ".taskmanager") as db, db.get_state_connection():
            assert held(root)
        assert not any(t.endswith("state.db") for t in held(root).values())
        with pytest.raises(RuntimeError), DatabaseManager(root / ".taskmanager") as db:
            with db.get_state_connection():
                pass
            raise RuntimeError("boom")
        assert not any(t.endswith("state.db") for t in held(root).values())


def test_closing_a_container_closes_its_manager_and_claims_close_closes_its_container(
    root: Path,
) -> None:
    from dishka import make_container

    with leaving_nothing_open(root):
        container = make_container(TaskManagerProvider(root))
        db = container.get(DatabaseManager)
        with db.get_state_connection():
            pass
        assert any(t.endswith("state.db") for t in held(root).values())
        container.close()
        assert not held(root)
        claims = Claims.open(root)
        claims.nodes.get_node(NODE)
        assert held(root)
        # Held so that dropping the container does not close the manager by refcount.
        kept = claims._container
        claims.close()
        claims.close()
        assert not held(root)
        assert kept is not None


def test_an_archived_repository_is_closed_by_closing_its_manager(root: Path) -> None:
    with leaving_nothing_open(root):
        repo: Any = archived_repo(root)
        assert held(root)
        repo.db.close()


@pytest.fixture
def closed_claims(monkeypatch: pytest.MonkeyPatch) -> list[Claims]:
    """Each `Claims` closed, kept alive so that dropping one never closes it by refcount."""
    closed: list[Claims] = []
    original = Claims.close

    def close(self: Claims) -> None:
        closed.append(self)
        original(self)

    monkeypatch.setattr(Claims, "close", close)
    return closed


def test_each_job_runner_closes_the_claims_it_opened(
    root: Path, closed_claims: list[Claims], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["command"])
    assert merge_runner.main(["run", make_job(root, JobKind.MERGE), "--root", str(root)]) == 0
    assert len(closed_claims) == 1
    assert command.main(["run", make_job(root, JobKind.COMMAND), "--root", str(root)]) == 0
    assert len(closed_claims) == 2


def test_an_export_closes_the_claims_it_read_the_caps_from(
    root: Path, closed_claims: list[Claims]
) -> None:
    assert tm(root, "export", str(root / "out")).exit_code == 0
    assert len(closed_claims) == 1


def test_a_job_command_closes_the_landing_it_opened(
    root: Path, closed_claims: list[Claims]
) -> None:
    tm(root, "job", "log", "NOPE")
    assert len(closed_claims) == 1


def test_a_pre_lifecycle_check_closes_each_manager_it_made(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[DatabaseManager] = []
    closed: list[DatabaseManager] = []
    init, close = DatabaseManager.__init__, DatabaseManager.close

    def tracked_init(self: DatabaseManager, taskmanager_dir: Path) -> None:
        made.append(self)
        init(self, taskmanager_dir)

    def tracked_close(self: DatabaseManager) -> None:
        closed.append(self)
        close(self)

    monkeypatch.setattr(DatabaseManager, "__init__", tracked_init)
    monkeypatch.setattr(DatabaseManager, "close", tracked_close)
    assert tm(root, "task", "get", "NOPE").exit_code == 1
    with pytest.raises(ValueError, match="no pre-lifecycle estate"):
        DatabaseManager.archive_pre_lifecycle(root)
    assert tm(root, "db", "migrate").exit_code == 0
    assert made
    assert all(m in closed for m in made)


def test_a_migration_whose_read_fails_closes_the_manager_it_made(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[DatabaseManager] = []
    closed: list[DatabaseManager] = []
    init, close = DatabaseManager.__init__, DatabaseManager.close

    def tracked_init(self: DatabaseManager, taskmanager_dir: Path) -> None:
        made.append(self)
        init(self, taskmanager_dir)

    def tracked_close(self: DatabaseManager) -> None:
        closed.append(self)
        close(self)

    def unreadable(_db: DatabaseManager) -> None:
        raise RuntimeError("unreadable")

    monkeypatch.setattr(DatabaseManager, "__init__", tracked_init)
    monkeypatch.setattr(DatabaseManager, "close", tracked_close)
    monkeypatch.setattr(setup, "read_graph", unreadable)
    assert tm(root, "db", "migrate").exit_code == 1
    assert made
    assert all(m in closed for m in made)
