from pathlib import Path

import pytest
from lifecycle_estate import attach_landing
from support.owned import tok
from support.repos import git
from test_gate_attribution import PATTERN, land, open_estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, DecisionStatus, JobState, Status
from taskmanager.engine import gates
from taskmanager.engine.config import Gate

ONE_CASE = '<testsuite><testcase classname="s" name="a"/></testsuite>'
NO_CASE = "<testsuite/>"
COUNT = r"(\d+) passed"
WORD = r"(\w+) passed"


def writes(report: str) -> str:
    return f"printf '%s' '{report}' > report.xml"


@pytest.mark.parametrize(
    ("command", "junit", "tests_ran", "why"),
    [
        (writes(ONE_CASE), "report.xml", None, None),
        (writes(NO_CASE), "report.xml", None, "test report report.xml holds 0 tests"),
        ("true", "out/*.xml", None, "no test report matches out/*.xml"),
        (writes("<testsuite"), "report.xml", None, "test report report.xml could not be read"),
        ("echo 3 passed", None, COUNT, None),
        ("echo 0 passed", None, COUNT, f"the gate ran 0 tests (tests_ran {COUNT!r})"),
        (
            "echo all good",
            None,
            COUNT,
            f"the gate's output never matched tests_ran {COUNT!r} with a count",
        ),
        (
            "echo some passed",
            None,
            WORD,
            f"the gate's output never matched tests_ran {WORD!r} with a count",
        ),
        ("true", None, None, None),
    ],
)
def test_run_gate_with_a_green_exit_names_why_it_ran_no_tests(
    tmp_path: Path, command: str, junit: str | None, tests_ran: str | None, why: str | None
) -> None:
    run = gates.run_gate(command, tmp_path, 10, junit, tests_ran)

    assert (run.exit_code, run.no_tests) == (0, why)


def test_a_landing_whose_gate_ran_no_tests_stops_for_the_owner_and_resumes_at_the_gate(
    estate: Path,
) -> None:
    gate = Gate(
        command="test -f fixed.txt && echo 1 passed || echo 0 passed",
        tests_ran=COUNT,
        failing_pattern=PATTERN,
    )
    claims = open_estate(estate, gate)

    job, state = land(claims, "T1", {"feature.py": "x = 1\n"})

    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "no tests")
    assert f"the gate ran 0 tests (tests_ran {COUNT!r})" in str(job.result["detail"])
    assert "merge(T1)" not in git(claims.root / "api", "log", "--format=%s", "origin/main")
    [ask] = [n.id for n in claims.nodes.list_nodes(NodeKind.DECISION, DecisionStatus.OPEN)]
    refused = claims.start("T1", "resolver", "s2")
    assert (refused.action, refused.reason) == (Action.BLOCKED, f"awaiting decision {ask}")
    claims.ops.answer_decision(ask, "fixed")
    handed = claims.start("T1", "resolver", "s2")
    assert (handed.action, handed.job) == (Action.MERGE, job.id)
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "fixed.txt").write_text("x\n")
    git(worktree, "add", "fixed.txt")
    git(worktree, "commit", "-q", "-m", "add the test the gate counts")

    assert attach_landing(claims).resume(job.id, token=tok(claims, "T1")) == JobState.SUCCEEDED
    assert git(claims.root / "api", "show", "origin/main:fixed.txt") == "x"
    node = claims.nodes.get_node("T1")
    assert node is not None and node.status == Status.COMPLETED


@pytest.mark.parametrize("pattern", ["passed", r"(\d+) of (\d+)", "(unclosed"])
def test_a_tests_ran_pattern_without_exactly_one_group_is_refused(pattern: str) -> None:
    with pytest.raises(ValueError, match="tests_ran"):
        Gate(command="make test", tests_ran=pattern)
