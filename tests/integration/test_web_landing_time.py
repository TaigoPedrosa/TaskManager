import json
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from support.owned import owned_args
from support.proofs import prove_estate
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.web.app import create_app

runner = CliRunner()
FIXTURE = Path(__file__).parents[1] / "web" / "fixtures" / "landing.json"
OPAQUE = {"result"}


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def kind(value: Any) -> str:
    if value is None:
        return "null"
    return {bool: "bool", int: "number", float: "number"}.get(type(value), type(value).__name__)


def shape(value: Any, key: str = "") -> Any:
    """The keys of every dict and the value types of every leaf; the elements of a list merge into
    one shape, and a null is compatible with any type."""
    if key in OPAQUE:
        return {"dict"}
    if isinstance(value, dict):
        return {k: shape(v, k) for k, v in value.items()}
    if isinstance(value, list):
        merged: Any = None
        for item in value:
            merged = merge(merged, shape(item))
        return [] if merged is None else [merged]
    return {kind(value)}


def merge(left: Any, right: Any) -> Any:
    if left is None:
        return right
    if isinstance(left, dict) and isinstance(right, dict):
        return {k: merge(left.get(k), right.get(k)) for k in left.keys() | right.keys()}
    if isinstance(left, list) and isinstance(right, list):
        return [merge(*(x[0] if x else None for x in (left, right)))] if left or right else []
    if isinstance(left, set) and isinstance(right, set):
        return left | right
    return left


def same_shape(real: Any, fixed: Any, path: str = "$") -> list[str]:
    if isinstance(real, dict) and isinstance(fixed, dict):
        out = (
            [f"{path}: keys {sorted(real)} != {sorted(fixed)}"]
            if real.keys() != fixed.keys()
            else []
        )
        for k in real.keys() & fixed.keys():
            out += same_shape(real[k], fixed[k], f"{path}.{k}")
        return out
    if isinstance(real, list) and isinstance(fixed, list):
        if real and fixed:
            return same_shape(real[0], fixed[0], f"{path}[]")
        return []
    if isinstance(real, set) and isinstance(fixed, set):
        left, right = real - {"null"}, fixed - {"null"}
        return (
            [f"{path}: {sorted(left)} not in {sorted(right)}"]
            if left and right and not left <= right
            else []
        )
    return [f"{path}: {real} != {fixed}"]


# The body sends no result, worktree or pid of a job: no reader draws them.
UNSENT_JOB_KEYS = {"node_id", "pid", "result", "worktree"}


def landed(estate: Path) -> str:
    core = copy_repo(estate.parent / "origin.git", estate / "core")
    for args in (
        ("config", "set", "repos.core.gates.main.command", "true"),
        ("spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix"),
        ("plan", "add", "P", "--spec", "S1", "--slug", "P1"),
        ("task", "add", "t", "--plan", "S1-P1", "--slug", "t"),
    ):
        done = tm(estate, *args)
        assert done.exit_code == 0, done.output
    assert tm(estate, "task", "update", "S1-P1-t", "--repo", "core").exit_code == 0
    declared = tm(estate, "task", "update", "S1-P1-t", "--set", 'declared_files=["a.py"]')
    assert declared.exit_code == 0, declared.output
    prove_estate(estate)
    git(core, "checkout", "-q", "-b", "tm/S1-P1-t")
    (core / "a.py").write_text("branch\n")
    git(core, "add", "a.py")
    git(core, "commit", "-q", "-m", "branch a")
    git(core, "checkout", "-q", "main")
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
    waited = tm(estate, "job", "status", merge["job"], "--wait", "60")
    assert waited.exit_code == 0, waited.output
    assert json.loads(waited.stdout)["state"] == "succeeded"
    return merge["job"]


def test_a_landing_the_cli_ran_reaches_the_estate_and_the_body_in_the_fixtures_shape(
    estate: Path,
) -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    job_id = landed(estate)
    status = json.loads(tm(estate, "job", "status", job_id).stdout)
    with TestClient(create_app(estate)) as client:
        landings = client.get("/api/estate").json()["landings"]
        jobs = client.get("/api/nodes/S1-P1-t").json()["jobs"]
    entry = next(x for x in landings if x["id"] == job_id)
    body_job = next(j for j in jobs if j["id"] == job_id)

    assert same_shape(shape(entry), shape(fixture["landing"])) == []
    sent = {k: v for k, v in fixture["job"].items() if k not in UNSENT_JOB_KEYS}
    assert same_shape(shape(body_job), shape(sent)) == []
    assert entry["phases"] == body_job["phases"] == status["phases"]
    assert entry["phases"][0]["step"] == "start"
    assert entry["rows"] != []


def test_the_fixtures_expect_is_what_the_job_methods_give_at_its_now() -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    job = Job.model_validate(fixture["job"])
    now = datetime.fromisoformat(fixture["now"])

    assert fixture["expect"] == {
        "active": job.active_seconds(now),
        "parked": job.parked_seconds(now),
        "gate": job.gate_seconds(),
        "lock": job.lock_seconds(),
    }
