"""`tm gate run`, the baseline it stores, and the hold on a spec's first claim until a baseline that
ran tests sits at a commit the target's head contains."""

import json
from pathlib import Path

import pytest
from lifecycle_estate import add
from support.repos import git
from test_gate_attribution import (
    BASE,
    ONE,
    TWO,
    Control,
    branch_with,
    land,
    open_estate,
    push_base,
    scripted,
    write_script,
)
from test_gate_attribution import control as hangs  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import GateRun
from taskmanager.core.status import Action, JobState
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine import gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate
from taskmanager.engine.discovery import discover

runner = CliRunner()
HELD = "gate unproved on api main: run tm gate run api --spec S1"


@pytest.fixture
def script(tmp_path: Path) -> Path:
    return write_script(tmp_path)


@pytest.fixture(autouse=True)
def _gates_proved() -> None:
    """The suite's own bypass of the hold is what this file tests."""


def spec_estate(
    estate: Path, script: Path, base: dict[str, str] | None = None, rerun: bool = True
) -> Claims:
    gate = scripted(script)
    claims = open_estate(
        estate, gate if rerun else gate.model_copy(update={"rerun": None}), BASE | (base or {})
    )
    add(claims, "S1", NodeKind.SPEC)
    add(claims, "T1", parent="S1")
    return claims


def prove(estate: Path, *args: str) -> tuple[int, str]:
    done = runner.invoke(app, ["gate", "run", "api", "--spec", "S1", *args, "-C", str(estate)])
    return done.exit_code, done.output


def unproved(claims: Claims, node_id: str = "T1") -> str | None:
    snap = claims.snapshots.build()
    return claims.gate_unproved(claims.node(node_id), snap)


def baselines(claims: Claims, gate: Gate) -> list[tuple[str, int | None]]:
    return CacheRepository(claims.nodes.db).baselines("api", gates.baseline_key(gate, None))


def test_a_spec_with_no_baseline_holds_its_first_claim_and_names_the_command(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script)

    started = claims.start("T1", "a", "s1")
    data = json.loads(discover(claims, None, "s1", 10, 10)[0])

    assert (started.action, started.reason) == (Action.BLOCKED, HELD)
    assert f"T1: {HELD}" in data["held"]
    assert data["chosen"] == []


def test_a_gate_run_prints_its_result_and_its_baseline_lifts_the_hold(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script)

    code, output = prove(estate)

    head = git(claims.root / "api", "rev-parse", "origin/main")
    assert (code, output) == (0, f"commit: {head}\nexit code: 0\ntests ran: 2\nfailing: none\n")
    assert unproved(claims) is None
    assert claims.start("T1", "a", "s1").action == Action.IMPLEMENT


def test_a_red_run_prints_its_failing_ids_and_a_landing_reuses_it_as_the_base(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script, {"red.txt": f"{ONE}\n"}, rerun=False)

    code, output = prove(estate)

    assert (code, output.splitlines()[1:]) == (
        0,
        ["exit code: 1", "tests ran: 2", f"failing: {ONE}"],
    )
    add(claims, "T2", parent="S1")
    job, state = land(claims, "T2", {"red.txt": f"{ONE}\n{TWO}\n"})
    assert state == JobState.OWN_DEFECT
    assert [t.split(":")[0] for t in job.result["gate_times"]] == ["gate tip"]


def test_a_baseline_at_an_older_commit_of_the_target_proves_and_one_off_it_does_not(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script)
    older = git(claims.root / "api", "rev-parse", "origin/main")
    branch_with(claims.root / "api", "side", {"side.txt": "x\n"})
    side = git(claims.root / "api", "rev-parse", "side")
    push_base(claims.root / "api", {"newer.txt": "y\n"})

    assert prove(estate, "--ref", side)[0] == 0
    assert unproved(claims) == HELD
    code, output = prove(estate, "--ref", older)

    assert (code, output.splitlines()[0]) == (0, f"commit: {older}")
    assert unproved(claims) is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--ref", "nowhere"], "nowhere does not resolve in api"),
        (["--spec", "T1"], "T1 is not a spec"),
    ],
)
def test_a_gate_run_refuses_a_ref_that_resolves_to_nothing_and_a_node_that_is_no_spec(
    estate: Path, script: Path, args: list[str], message: str
) -> None:
    spec_estate(estate, script)
    argv = ["gate", "run", "api", "--spec", "S1", "-C", str(estate)]
    if args[0] == "--spec":
        argv[4] = args[1]
    else:
        argv += args

    done = runner.invoke(app, argv)

    assert done.exit_code == 1
    assert message in done.output


def test_a_gate_run_refuses_a_repository_whose_main_gate_names_no_failure(
    estate: Path, script: Path
) -> None:
    claims = open_estate(estate, Gate(command="true"))
    add(claims, "S1", NodeKind.SPEC)

    code, output = prove(estate)

    assert code == 1
    assert "gates.main is not configured with a junit report or a failing_pattern" in output


def test_a_repository_whose_gate_names_no_failure_is_left_to_the_ungated_hold(
    estate: Path, script: Path
) -> None:
    claims = open_estate(estate, Gate(command="true"))
    add(claims, "S1", NodeKind.SPEC)
    add(claims, "T1", parent="S1")

    assert unproved(claims) is None


def test_a_timed_out_run_and_a_run_that_ran_no_test_fail_and_prove_nothing(
    estate: Path, script: Path, request: pytest.FixtureRequest
) -> None:
    claims = open_estate(estate, scripted(script, hang=" --hang"), BASE | {"tests.txt": ""})
    add(claims, "S1", NodeKind.SPEC)
    add(claims, "T1", parent="S1")

    empty = prove(estate)
    control: Control = request.getfixturevalue("hangs")
    control.hang = "tip"
    late = prove(estate)

    assert empty[0] == 1
    assert "the run proves nothing: test report .gate/report.xml holds 0 tests" in empty[1]
    assert late[0] == 1
    assert "the run proves nothing: it timed out" in late[1]
    assert unproved(claims) == HELD


def test_a_run_that_failed_outside_its_tests_is_printed_but_stores_no_baseline(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script, {"gate.txt": "boom\n"})

    code, output = prove(estate)

    assert (code, output.splitlines()[1:]) == (0, ["exit code: 1", "tests ran: 2", "failing: none"])
    assert unproved(claims) == HELD


def test_a_task_claimed_under_the_spec_and_a_node_under_no_spec_are_never_held(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script)
    add(claims, "T2", parent="S1")
    add(claims, "LOOSE")

    assert unproved(claims, "LOOSE") is None
    assert unproved(claims, "S1") == HELD
    claims.nodes.save_node(
        claims.node("T2").model_copy(update={"status": "FAILED"}),
    )
    assert unproved(claims) is None


def test_a_landing_that_moves_the_target_stores_its_green_tip_and_a_red_push_stores_none(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script)
    gate = claims.config.repos["api"].gates["main"]

    add(claims, "T2", parent="S1")
    job, state = land(claims, "T2", {"a.txt": "a\n"})

    pushed = git(claims.root / "api", "rev-parse", "origin/main")
    assert state == JobState.SUCCEEDED
    assert baselines(claims, gate)[0] == (pushed, 2)
    assert "green_tip" not in job.result


def test_a_tip_that_pushes_on_a_subset_of_the_base_failures_stores_no_baseline(
    estate: Path, script: Path
) -> None:
    claims = spec_estate(estate, script, {"red.txt": f"{ONE}\n{TWO}\n"}, rerun=False)
    gate = claims.config.repos["api"].gates["main"]
    add(claims, "T2", parent="S1")

    _, state = land(claims, "T2", {"red.txt": f"{ONE}\n"})

    pushed = git(claims.root / "api", "rev-parse", "origin/main")
    assert state == JobState.SUCCEEDED
    assert pushed not in [sha for sha, _ in baselines(claims, gate)]


@pytest.mark.parametrize(
    ("junit", "ran", "proves"),
    [
        (".gate/*.xml", None, False),
        (".gate/*.xml", 0, False),
        (None, None, True),
        (".gate/*.xml", 3, True),
    ],
    ids=["unknown-count-of-a-counting-gate", "zero-tests", "uncounted-gate", "tests-ran"],
)
def test_a_stored_baseline_proves_only_where_it_ran_tests(
    estate: Path, script: Path, junit: str | None, ran: int | None, proves: bool
) -> None:
    claims = spec_estate(estate, script)
    gate = Gate(command="true", junit=junit, failing_pattern=r"^(FAIL \S+)$")
    head = git(claims.root / "api", "rev-parse", "origin/main")
    cache = CacheRepository(claims.nodes.db)
    cache.put_baseline(
        "api", head, gates.baseline_key(gate, None), GateRun(0, frozenset(), "", tests_ran=ran)
    )

    assert gates.proved(cache, claims.root / "api", "api", gate, None, head) is proves
