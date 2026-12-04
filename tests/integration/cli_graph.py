"""A spec tree built through the CLI once per session and copied per test.

SPEC  -> PLAN  -> A, B (depends on A, A holds a file_exists row), PLAN2 -> C
SPEC2 -> PLAN3 -> D
decision Q
"""

import gc
import shutil
from pathlib import Path

import pytest
from support.seeds import checkpoint
from typer.testing import CliRunner

from taskmanager.cli.main import app

BUILD = (
    ("spec", "add", "Spec", "--slug", "SPEC"),
    ("spec", "add", "Spec Two", "--slug", "SPEC2"),
    ("plan", "add", "Plan", "--spec", "SPEC", "--slug", "PLAN"),
    ("plan", "add", "Plan Two", "--spec", "SPEC", "--slug", "PLAN2"),
    ("plan", "add", "Plan Three", "--spec", "SPEC2", "--slug", "PLAN3"),
    ("task", "add", "First", "--plan", "SPEC-PLAN", "--slug", "A"),
    ("task", "add", "Second", "--plan", "SPEC-PLAN", "--slug", "B"),
    ("task", "add", "Third", "--plan", "SPEC-PLAN2", "--slug", "C"),
    ("task", "add", "Fourth", "--plan", "SPEC2-PLAN3", "--slug", "D"),
    ("task", "depends", "SPEC-PLAN-B", "--add", "SPEC-PLAN-A"),
    ("verify", "add", "SPEC-PLAN-A", "--type", "file_exists", "--target", "nope.txt"),
    ("decision", "add", "Which?", "--slug", "Q"),
)


@pytest.fixture(scope="session")
def graph_template(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("graph-template") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    runner = CliRunner()
    for args in BUILD:
        done = runner.invoke(app, [*args, "-C", str(root)])
        assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


@pytest.fixture
def graph(graph_template: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "estate"
    shutil.copytree(graph_template, copy, symlinks=True)
    return copy
