"""A landing writes the brief report into every record it leaves and the full report into the
verify run of its job log."""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import JobState
from taskmanager.engine.claims import Claims
from taskmanager.engine.gates import TAIL_CHARS
from taskmanager.web.app import create_app

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import make_repo, unsynced  # noqa: F401
from test_gate_attribution import BASE, ONE, Control, open_estate
from test_gate_attribution import control as owner_control  # noqa: F401
from test_gate_attribution import script as owner_script  # noqa: F401
from test_landing import TRUE, estate_with, land, reviewed_task
from test_own_verify_baseline import ROW, gate_for, landing_of

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()


@pytest.fixture
def gate_script(request: pytest.FixtureRequest) -> Path:
    found: Path = request.getfixturevalue("owner_script")
    return found


@pytest.fixture
def gate_control(request: pytest.FixtureRequest) -> Control:
    found: Control = request.getfixturevalue("owner_control")
    return found


PASS_LINES = [f"passrow-line-{i:05d}" for i in range(5500)]
FAIL_LINES = [f"failrow-line-{i:05d}" for i in range(560)]


def printing(claims: Claims, label: str, lines: list[str], exit_code: int) -> None:
    feed = claims.root / f"{label.replace(' ', '-')}.txt"
    feed.write_text("\n".join(lines) + "\n")
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.TEST_COMMAND,
            target_path=label,
            expected_pattern=f"cat {feed}; exit {exit_code}",
        )
    )


def untimed(text: str) -> str:
    """A row header's timing differs from run to run."""
    return re.sub(r" \(\d+\.\d+ s\)", "", text)


def tm(claims: Claims, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(claims.root)])
    assert result.exit_code == 0, result.output
    return result.output


def landed(tmp_path: Path, *, fails: bool) -> tuple[Claims, str, JobState]:
    claims, landing = estate_with(tmp_path, TRUE)
    reviewed_task(claims)
    printing(claims, "passing row", PASS_LINES, 0)
    printing(claims, "failing row", FAIL_LINES, 1 if fails else 0)
    job_id, state = land(claims, landing)
    return claims, job_id, state


def log_path(claims: Claims, job_id: str) -> Path:
    return claims.root / ".taskmanager" / "jobs" / f"{job_id}.log"


def only_in_the_log(text: str) -> None:
    assert "passrow-line-00000" not in text
    assert "failrow-line-00000" not in text


def finding_text(claims: Claims, job_id: str) -> str:
    lead = (
        f"own verifications red at the merge (full output: {log_path(claims, job_id)}, run "
        "verify):\n"
    )
    tail = "\n".join(FAIL_LINES)[-TAIL_CHARS:]
    tail = tail[tail.index("\n") + 1 :]
    return (
        f"{lead}PASS file_absent T1.absent\nPASS test_command passing row\n"
        f"FAIL test_command failing row: [output cut to its last {len(tail)} characters]\n{tail}"
    ).rstrip("\n")


def breaks_of(findings: list[dict[str, Any]]) -> str:
    assert len(findings) == 1
    return str(findings[0]["breaks"])


def test_a_red_landing_leaves_the_brief_report_in_every_record(tmp_path: Path) -> None:
    claims, job_id, state = landed(tmp_path, fails=True)
    assert state == JobState.OWN_DEFECT
    want = f"api: {finding_text(claims, job_id)}"

    found = json.loads(tm(claims, "finding", "list", "T1", "--json"))
    assert untimed(breaks_of(found)).startswith(want)
    assert breaks_of(found).count("failrow-line-00559") == 1
    merge = tm(claims, "section", "get", "T1:merge")
    assert want in untimed(merge)
    got = tm(claims, "task", "get", "T1", "--json")
    assert want.replace("\n", "\\n") in untimed(got)
    rendered = tm(claims, "render", "T1")
    assert want.split("\n", 1)[1] in untimed(rendered)
    for text in (breaks_of(found), merge, got, rendered):
        only_in_the_log(text)

    job = claims.jobs.get(job_id)
    assert job is not None
    assert untimed(str(job.result["finding"])) == finding_text(claims, job_id)
    assert (
        untimed(str(job.result["own_verify"])) == finding_text(claims, job_id).split("):\n", 1)[1]
    )

    with TestClient(create_app(claims.root)) as client:
        sent = client.get("/api/nodes/T1").json()
    assert untimed(breaks_of(sent["findings"])).startswith(want)


def test_a_red_landing_keeps_both_rows_whole_in_the_verify_run_of_its_log(tmp_path: Path) -> None:
    claims, job_id, _ = landed(tmp_path, fails=True)

    run = tm(claims, "job", "log", job_id, "--run", "verify")

    assert run.startswith("=== verify ") and run.splitlines()[0].endswith(" red ===")
    assert run.count("passrow-line-00000") == 1 and run.count("passrow-line-05499") == 1
    assert run.count("failrow-line-00000") == 1 and run.count("failrow-line-00559") == 1
    assert log_path(claims, job_id).read_text().count("=== verify ") == 1


def test_a_green_landing_records_the_row_headers_and_logs_the_rows_in_full(
    tmp_path: Path,
) -> None:
    claims, job_id, state = landed(tmp_path, fails=False)
    assert state == JobState.SUCCEEDED

    merge = tm(claims, "section", "get", "T1:merge")
    assert "PASS test_command passing row\nPASS test_command failing row" in untimed(merge)
    only_in_the_log(merge)
    run = tm(claims, "job", "log", job_id, "--run", "verify")
    assert run.splitlines()[0].endswith(" green ===")
    assert "passrow-line-05499" in run and "failrow-line-00559" in run


def test_a_red_landing_survives_an_export_and_restore_with_the_same_finding(
    tmp_path: Path,
) -> None:
    claims, job_id, _ = landed(tmp_path, fails=True)
    archive = tmp_path / "export"
    tm(claims, "export", str(archive))
    fresh = tmp_path / "second" / "estate"
    fresh.mkdir(parents=True)
    make_repo(fresh, "api")
    restored = runner.invoke(app, ["restore", str(archive), "-C", str(fresh)])
    assert restored.exit_code == 0, restored.output

    here = json.loads(tm(claims, "finding", "list", "T1", "--json"))
    there = json.loads(
        runner.invoke(app, ["finding", "list", "T1", "--json", "-C", str(fresh)]).output
    )

    assert breaks_of(there) == breaks_of(here)
    assert finding_text(claims, job_id) in untimed(breaks_of(there))


def test_a_row_red_on_a_test_named_before_the_cut_is_still_attributed_to_the_target(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    padded = ROW.replace(
        'echo "$out";', "echo \"$out\"; head -c 6000 /dev/zero | tr '\\0' x; echo;"
    )
    claims = open_estate(estate, gate_for(gate_script), BASE | {"red.txt": f"{ONE}\n"})
    landing, job_id = landing_of(claims, {"other.txt": "x\n"}, padded)

    state = landing.run(job_id)

    job = claims.jobs.get(job_id)
    assert job is not None
    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "target red")
    assert job.result["shared_failing"] == [ONE]
    assert ONE not in str(job.result["report"])
    assert "x" * 100 in str(job.result["report"])
    assert ONE in tm(claims, "job", "log", job_id, "--run", "verify")
