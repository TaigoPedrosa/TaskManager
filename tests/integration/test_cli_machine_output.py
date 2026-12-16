import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.closing import closed_with_test
from support.leases import take_lease
from typer.testing import CliRunner

from taskmanager import __version__
from taskmanager.cli.main import app
from taskmanager.core.models import Job, JobPhase, Lease, PhasePart
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import create_container

pytest_plugins = ["integration.cli_graph"]

runner = CliRunner()


def _tm(root: Path, *args: str) -> Any:
    res = runner.invoke(app, [*args, "--path", str(root)])
    assert res.exit_code == 0, res.output
    return res


def _job(root: Path, node_id: str, state: JobState) -> str:
    jobs = closed_with_test(create_container(root)).get(JobRepository)
    return jobs.create(
        Job(kind=JobKind.MERGE, node_id=node_id, repo=".", target="main", state=state)
    ).id


def _lease(root: Path, node_id: str) -> None:
    take_lease(
        closed_with_test(create_container(root)).get(RuntimeRepository),
        Lease(
            task_id=node_id,
            agent_id="a1",
            session_id="s1",
            branch_name=f"tm/{node_id}",
            ttl_seconds=3600,
            token="tok1",
        ),
        [],
    )


LISTINGS = [
    ("spec", "list"),
    ("plan", "list"),
    ("task", "list"),
    ("decision", "list"),
    ("run", "list"),
    ("job", "list"),
    ("verify", "list", "SPEC-PLAN-A"),
    ("attachments", "SPEC-PLAN-A"),
    ("config", "list"),
    ("audit", "list"),
    ("next",),
    ("spec", "get", "SPEC"),
    ("plan", "get", "SPEC-PLAN"),
    ("task", "get", "SPEC-PLAN-A"),
]


@pytest.mark.parametrize("command", LISTINGS, ids=" ".join)
def test_listing_with_json_and_yaml_parses_to_the_same_document(
    graph: Path, command: tuple[str, ...]
) -> None:
    as_json = json.loads(_tm(graph, *command, "--json").stdout)
    as_yaml = yaml.safe_load(_tm(graph, *command, "--yaml").stdout)
    assert as_json == as_yaml
    assert as_json not in (None, "")


@pytest.mark.parametrize("flag", ["--json", "--yaml"])
def test_verify_run_with_machine_flag_parses_and_keeps_the_failing_exit(
    graph: Path, flag: str
) -> None:
    res = runner.invoke(
        app, ["verify", "run", "SPEC-PLAN-A", "--ref", "HEAD", flag, "--path", str(graph)]
    )
    assert res.exit_code == 1, res.output
    doc = yaml.safe_load(res.stdout)
    assert doc["passed"] is False
    assert doc["results"][0]["verification_type"] == "file_exists"
    assert doc["results"][0]["passed"] is False


def test_version_prints_the_package_version() -> None:
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert res.stdout.strip() == f"tm {__version__}"


def test_spec_get_json_names_its_children(graph: Path) -> None:
    doc = json.loads(_tm(graph, "spec", "get", "SPEC", "--json").stdout)
    assert doc["id"] == "SPEC"
    assert doc["children"] == ["SPEC-PLAN", "SPEC-PLAN2"]


def test_task_list_state_filters_on_the_derived_state(graph: Path) -> None:
    rows = json.loads(_tm(graph, "task", "list", "--state", "BLOCKED_BY_TASK", "--json").stdout)
    assert [r["id"] for r in rows] == ["SPEC-PLAN-B"]
    ready = json.loads(_tm(graph, "task", "list", "--state", "READY", "--json").stdout)
    assert "SPEC-PLAN-A" in [r["id"] for r in ready]
    assert "SPEC-PLAN-B" not in [r["id"] for r in ready]


def test_spec_and_plan_list_state_filter_on_the_derived_state(graph: Path) -> None:
    for kind in ("spec", "plan"):
        rows = json.loads(_tm(graph, kind, "list", "--state", "STALE", "--json").stdout)
        assert rows == []


def test_job_list_filters_by_node_and_state(graph: Path) -> None:
    live = _job(graph, "SPEC-PLAN-A", JobState.NEEDS_AGENT)
    done = _job(graph, "SPEC-PLAN-A", JobState.SUCCEEDED)
    other = _job(graph, "SPEC-PLAN-B", JobState.RUNNING)

    every = json.loads(_tm(graph, "job", "list", "--json").stdout)
    assert [j["id"] for j in every] == [live, done, other]
    by_node = json.loads(_tm(graph, "job", "list", "--node", "SPEC-PLAN-A", "--json").stdout)
    assert [j["id"] for j in by_node] == [live, done]
    by_state = json.loads(
        _tm(graph, "job", "list", "--state", "succeeded", "--state", "running", "--json").stdout
    )
    assert [j["id"] for j in by_state] == [done, other]


def test_run_list_shows_live_jobs_only(graph: Path) -> None:
    live = _job(graph, "SPEC-PLAN-A", JobState.RUNNING)
    _job(graph, "SPEC-PLAN-A", JobState.EXPIRED)
    doc = json.loads(_tm(graph, "run", "list", "--json").stdout)
    assert [j["id"] for j in doc["jobs"]] == [live]
    assert live in _tm(graph, "run", "list").stdout


def _timed_landing(root: Path) -> str:
    """A landing that ran 45 s in a step, 723 s of it in the gate, and was parked afterwards."""
    jobs = closed_with_test(create_container(root)).get(JobRepository)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    gate = PhasePart(name="gate_tip", started_at=start, seconds=723.0, ok=True)
    lock = PhasePart(name="lock_wait", started_at=start, seconds=3.0, ok=True, lock="branch")
    return jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="SPEC-PLAN-A",
            repo=".",
            target="main",
            state=JobState.SUCCEEDED,
            heartbeat=start + timedelta(hours=2),
            started_at=start,
            ended_at=start + timedelta(hours=2),
            phases=[
                JobPhase(
                    step="gate",
                    started_at=start,
                    ended_at=start + timedelta(seconds=45),
                    outcome="needs_agent",
                    parts=[gate, lock],
                ),
                JobPhase(
                    step="push",
                    started_at=start + timedelta(seconds=3645),
                    ended_at=start + timedelta(seconds=3645 + 75),
                    outcome="succeeded",
                ),
            ],
        )
    ).id


def test_job_and_run_lists_print_each_landings_start_and_times_and_leave_none_empty(
    graph: Path,
) -> None:
    timed = _timed_landing(graph)
    bare = _job(graph, "SPEC-PLAN-B", JobState.RUNNING)

    for command in (("job", "list"), ("run", "list")):
        out = runner.invoke(app, [*command, "--path", str(graph)], terminal_width=400).stdout
        header = next(line for line in out.splitlines() if "Job ID" in line)
        cells = {
            line.split("│")[1].strip(): [c.strip() for c in line.split("│")[1:-1]]
            for line in out.splitlines()
            if "│" in line and "Job ID" not in line
        }
        columns = [c.strip() for c in header.split("┃")[1:-1]]
        assert columns == [
            "Job ID", "Kind", "Node ID", "Repo", "Target", "State", "Step", "Started",
            "Active", "Gate", "Lock", "Parked", "Heartbeat",
        ]  # fmt: skip
        if command[0] == "job":
            row = dict(zip(columns, cells[timed], strict=True))
            assert (row["Active"], row["Gate"], row["Lock"], row["Parked"]) == (
                "2m 00s",
                "12m 03s",
                "3s",
                "1h 00m",
            )
            assert row["Started"].startswith("2026-01-01T00:00:00")
            empty = dict(zip(columns, cells[bare], strict=True))
            assert (empty["Started"], empty["Gate"], empty["Lock"], empty["Parked"]) == ("",) * 4


def test_job_status_job_list_and_task_get_json_carry_the_start_end_and_phases(
    graph: Path,
) -> None:
    timed = _timed_landing(graph)

    status = json.loads(_tm(graph, "job", "status", timed).stdout)
    listed = next(
        j for j in json.loads(_tm(graph, "job", "list", "--json").stdout) if j["id"] == timed
    )
    task = json.loads(_tm(graph, "task", "get", "SPEC-PLAN-A", "--json").stdout)
    on_task = next(j for j in task["jobs"] if j["id"] == timed)

    for doc in (status, listed, on_task):
        assert doc["started_at"] == "2026-01-01T00:00:00Z"
        assert doc["ended_at"] == "2026-01-01T02:00:00Z"
        assert [(p["step"], p["outcome"]) for p in doc["phases"]] == [
            ("gate", "needs_agent"),
            ("push", "succeeded"),
        ]
        assert [(q["name"], q["seconds"], q["lock"]) for q in doc["phases"][0]["parts"]] == [
            ("gate_tip", 723.0, None),
            ("lock_wait", 3.0, "branch"),
        ]


def test_task_get_fields_with_yaml_takes_dotted_keys(graph: Path) -> None:
    _lease(graph, "SPEC-PLAN-A")
    res = _tm(graph, "task", "get", "SPEC-PLAN-A", "--yaml", "--fields", "id,lease.agent_id")
    assert yaml.safe_load(res.stdout) == {"id": "SPEC-PLAN-A", "lease.agent_id": "a1"}


def test_config_get_mapping_prints_json(graph: Path) -> None:
    _tm(graph, "config", "set", "repos.app.default_branch", "trunk")
    out = _tm(graph, "config", "get", "repos").stdout
    assert json.loads(out)["app"]["default_branch"] == "trunk"
    listed = _tm(graph, "config", "list").stdout
    line = next(x for x in listed.splitlines() if x.startswith("repos = "))
    value = line.removeprefix("repos = ").rsplit("  (", 1)[0]
    assert json.loads(value)["app"]["default_branch"] == "trunk"


def test_heartbeat_with_another_agent_or_token_is_refused(graph: Path) -> None:
    _lease(graph, "SPEC-PLAN-A")
    for flag, value in (("--agent", "a2"), ("--token", "other")):
        res = runner.invoke(
            app, ["task", "heartbeat", "SPEC-PLAN-A", flag, value, "--path", str(graph)]
        )
        assert res.exit_code == 1, res.output
    _tm(graph, "task", "heartbeat", "SPEC-PLAN-A", "--agent", "a1", "--token", "tok1")
