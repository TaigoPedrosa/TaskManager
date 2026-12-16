"""The landing runner is a package that keeps every name the module it replaced defined or
imported, and still starts as `python -m taskmanager.engine.merge`."""

import importlib
import json
from pathlib import Path

import pytest
import yaml
from integration.flow_estate import based
from support.owned import owned_args
from support.polls import short_polls
from support.proofs import prove_estate
from support.reexports import imported_through, reexports
from support.repos import git
from typer.testing import CliRunner

from taskmanager.cli.main import app

STEPS = ["jobs", "resume", "build", "gate", "push", "verify", "stops", "sync"]


@pytest.mark.parametrize("step", STEPS)
def test_each_step_has_its_own_module(step: str) -> None:
    importlib.import_module(f"taskmanager.engine.merge.{step}")


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.engine.merge") - imported_through("taskmanager.engine.merge")
    assert not extra, sorted(extra)


def tm(root: Path, *args: str) -> str:
    done = CliRunner().invoke(app, [*owned_args(root, args), "-C", str(root)])
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output}"
    return done.stdout


def test_a_job_started_through_land_start_runs_as_a_detached_package_to_its_end(
    tmp_path: Path,
) -> None:
    root = based(tmp_path / "estate")
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    tm(root, "task", "update", "S1-P1-a", "--repo", "core")
    tm(root, "task", "update", "S1-P1-a", "--set", 'declared_files=["x.txt"]')
    prove_estate(root)
    claim = yaml.safe_load(
        tm(
            root,
            "task",
            "start",
            "S1-P1-a",
            "--agent",
            "a",
            "--session",
            "s",
            "--yaml",
            "--worktree-dir",
            str(tmp_path / "wt"),
        )
    )
    worktree = Path(claim["worktree"])
    (worktree / "x.txt").write_text("x\n")
    git(worktree, "add", "x.txt")
    git(worktree, "commit", "-q", "-m", "x")
    tm(root, "task", "complete", "S1-P1-a")
    tm(root, "task", "start", "S1-P1-a", "--agent", "a", "--session", "s")
    tm(root, "task", "review", "S1-P1-a", "--approve", "--clean")
    merge = yaml.safe_load(
        tm(root, "task", "start", "S1-P1-a", "--agent", "a", "--session", "s", "--yaml")
    )
    assert merge["action"] == "merge"

    with pytest.MonkeyPatch.context() as polls:
        short_polls(polls)
        job = json.loads(tm(root, "job", "status", merge["job"], "--wait", "120"))

    assert job["state"] == "succeeded", job
