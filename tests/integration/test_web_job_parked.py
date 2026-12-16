import json
import time
from pathlib import Path

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from support.owned import owned_args
from support.proofs import prove_estate
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def test_the_web_body_shows_the_job_parked_item_inside_the_merge_step_of_a_landing_the_cli_parked(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = copy_repo(estate.parent / "origin.git", estate / "core")
    for args in (
        ("spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix"),
        ("plan", "add", "P", "--spec", "S1", "--slug", "P1"),
        ("task", "add", "t", "--plan", "S1-P1", "--slug", "t"),
    ):
        assert tm(estate, *args).exit_code == 0
    assert tm(estate, "task", "update", "S1-P1-t", "--repo", "core").exit_code == 0
    declared = tm(estate, "task", "update", "S1-P1-t", "--set", 'declared_files=["a.py"]')
    assert declared.exit_code == 0, declared.output
    prove_estate(estate)
    git(core, "checkout", "-q", "-b", "tm/S1-P1-t")
    (core / "a.py").write_text("branch\n")
    git(core, "add", "a.py")
    git(core, "commit", "-q", "-m", "branch a")
    git(core, "checkout", "-q", "main")
    for key, value in (
        ("command", "exit 1"),
        ("failing_pattern", r"^(FAIL \S+)$"),
    ):
        done = tm(estate, "config", "set", f"repos.core.gates.parent.{key}", value)
        assert done.exit_code == 0, done.output
    for step in (
        lambda: tm(estate, "task", "complete", "S1-P1-t"),
        lambda: tm(estate, "task", "review", "S1-P1-t", "--approve", "--clean"),
    ):
        res = tm(estate, "task", "start", "S1-P1-t", "--agent", "agent-a", "--session", "s")
        assert res.exit_code == 0, res.output
        done = step()
        assert done.exit_code == 0, done.output
    merge = yaml.safe_load(
        tm(estate, "task", "start", "S1-P1-t", "--agent", "merger", "--session", "s").stdout
    )
    assert merge["action"] == "merge"
    real_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda seconds: real_sleep(min(seconds, 0.05)))
    waited = tm(estate, "job", "status", merge["job"], "--wait", "600")
    assert waited.exit_code == 0, waited.output
    state = json.loads(waited.stdout)["state"]
    assert state == "needs_agent"

    with TestClient(create_app(estate)) as client:
        steps = client.get("/api/nodes/S1-P1-t").json()["steps"]

    assert [(s["action"], s["ended"]) for s in steps][-1] == ("merge", None)
    assert steps[-1]["items"] == [
        {"kind": "job parked", "job": merge["job"], "reason": "unattributed"}
    ]
