"""An estate made by `tm init`, built once per session and copied per test."""

import gc
import shutil
from collections.abc import Generator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from support.seeds import checkpoint
from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.archive import _ensure_archive
from taskmanager.engine.claims.start import ClaimsStart

FAILING_PATTERN = r"^(FAIL \S+)$"


def init_estate(root: Path) -> None:
    runner = CliRunner()
    root.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init",),
        ("config", "set", "repos.core.gates.main.command", "true"),
        ("config", "set", "repos.core.gates.main.failing_pattern", FAILING_PATTERN),
    ):
        done = runner.invoke(app, [*args, "-C", str(root)])
        assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    # Building archive.db costs seconds on first use; every copy of the template skips it.
    _ensure_archive(root)


@pytest.fixture(scope="session")
def estate_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("estate-template") / "estate"
    init_estate(root)
    # A connection tm left open would checkpoint into the template when it is collected.
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


@pytest.fixture
def estate(estate_template: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "estate"
    shutil.copytree(estate_template, copy, symlinks=True)
    return copy


@pytest.fixture
def memory_estate(estate: Path) -> Generator[DatabaseManager]:
    """The code opens each database by file path, so no `:memory:` connection reaches it: the
    manager runs over the copy."""
    with DatabaseManager(estate / ".taskmanager") as manager:
        yield manager


@pytest.fixture(autouse=True)
def _gates_proved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A spec's first claim waits for a baseline of its gate at the target, which a test of any
    other behaviour would have to run first; a test of that wait defines this fixture itself."""
    monkeypatch.setattr(ClaimsStart, "gate_unproved", lambda self, node, snap: None)
