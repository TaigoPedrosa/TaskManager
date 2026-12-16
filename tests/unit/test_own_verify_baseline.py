"""A landing whose own verification rows are red parks for the target's red when every test they
name also fails at the target, and is the node's defect otherwise."""

import sys
from pathlib import Path

import pytest
from test_gate_attribution import (
    BASE,
    ONE,
    TWO,
    Control,
    claimed,
    open_estate,
    scripted,
)
from test_gate_attribution import control as owner_control  # noqa: F401
from test_gate_attribution import script as owner_script  # noqa: F401

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import JobKind, JobState
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge.resume import RESUME_AT

FAILED = r"^FAILED (\S+)$"
# Prints the ids red.txt lists at the ref the row reads, as a pytest summary does.
ROW = (
    'out=$(git -C api show "$TM_VERIFY_REF:red.txt" 2>/dev/null | sed "s/^/FAILED /"); '
    'test -z "$out" || { echo "$out"; exit 1; }'
)


@pytest.fixture
def gate_script(request: pytest.FixtureRequest) -> Path:
    found: Path = request.getfixturevalue("owner_script")
    return found


@pytest.fixture
def gate_control(request: pytest.FixtureRequest) -> Control:
    found: Control = request.getfixturevalue("owner_control")
    return found


def gate_for(script: Path, **keys: str) -> Gate:
    return scripted(script, **keys).model_copy(update={"failing_pattern": FAILED})


def row(claims: Claims, command: str = ROW) -> None:
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="own suite",
            expected_pattern=command,
        )
    )


def landing_of(claims: Claims, files: dict[str, str], command: str = ROW) -> tuple[MergeJobs, str]:
    landing, job_id = claimed(claims, "T1", files)
    row(claims, command)
    return landing, job_id


def test_a_row_red_only_on_tests_the_target_fails_parks_for_the_targets_red(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    claims = open_estate(estate, gate_for(gate_script), BASE | {"red.txt": f"{ONE}\n"})
    landing, job_id = landing_of(claims, {"other.txt": "x\n"})

    state = landing.run(job_id)

    job = claims.jobs.get(job_id)
    assert job is not None
    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "target red")
    assert job.result["shared_failing"] == [ONE]
    assert ONE in str(job.result["detail"])
    assert "finding" not in job.result


@pytest.mark.parametrize(
    ("base", "branch", "why"),
    [
        ({}, {"red.txt": f"{ONE}\n"}, ONE),
        (
            {},
            {
                "tests.txt": f"{ONE}\n{TWO}\ntests/test_c.py::test_new\n",
                "red.txt": "tests/test_c.py::test_new\n",
            },
            "tests/test_c.py::test_new",
        ),
        ({"red.txt": f"{ONE}\n"}, {"red.txt": f"{ONE}\n{TWO}\n"}, TWO),
    ],
    ids=["green-at-target", "absent-at-target", "one-shared-one-own"],
)
def test_a_row_red_on_a_test_the_target_passes_or_lacks_is_an_own_defect(
    estate: Path,
    gate_script: Path,
    gate_control: Control,
    base: dict[str, str],
    branch: dict[str, str],
    why: str,
) -> None:
    claims = open_estate(estate, gate_for(gate_script), BASE | base)
    landing, job_id = landing_of(claims, branch)

    state = landing.run(job_id)

    job = claims.jobs.get(job_id)
    assert job is not None
    assert state == JobState.OWN_DEFECT
    assert f"green on main: {why}" in str(job.result["finding"])


def test_a_row_whose_output_names_no_test_is_an_own_defect(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    claims = open_estate(estate, gate_for(gate_script), BASE | {"red.txt": f"{ONE}\n"})
    landing, job_id = landing_of(claims, {"other.txt": "x\n"}, "echo boom; exit 1")

    assert landing.run(job_id) == JobState.OWN_DEFECT


def test_a_gate_with_no_rerun_cannot_run_the_ids_at_the_target_so_the_row_is_an_own_defect(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    gate = gate_for(gate_script).model_copy(update={"rerun": None})
    claims = open_estate(estate, gate, BASE | {"red.txt": f"{ONE}\n"})
    landing, job_id = landing_of(claims, {"other.txt": "x\n"})

    assert landing.run(job_id) == JobState.OWN_DEFECT


def test_a_rerun_that_reports_nothing_at_the_target_leaves_the_row_an_own_defect(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    gate = gate_for(gate_script).model_copy(
        update={"rerun": f"{sys.executable} -c 'raise SystemExit(1)' {{failing}}"}
    )
    claims = open_estate(estate, gate, BASE | {"red.txt": f"{ONE}\n"})
    landing, job_id = landing_of(claims, {"other.txt": "x\n"})

    assert landing.run(job_id) == JobState.OWN_DEFECT


def test_a_rerun_past_its_timeout_at_the_target_stops_on_the_gate_timeout(
    estate: Path, gate_script: Path, gate_control: Control
) -> None:
    gate_control.hang = "base"
    claims = open_estate(
        estate, gate_for(gate_script, rerun_hang=" --hang"), BASE | {"red.txt": f"{ONE}\n"}
    )
    landing, job_id = landing_of(claims, {"other.txt": "x\n"})

    assert landing.run(job_id) == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None
    assert job.result["reason"] == "gate timeout"


def test_a_target_red_resumes_at_the_gate() -> None:
    assert RESUME_AT[JobKind.MERGE]["target red"] == "checks"
