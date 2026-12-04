from pathlib import Path

import pytest

from taskmanager.engine import gates
from taskmanager.engine.config import Gate

FAILING = r"^--- FAIL: (\S+)"


def test_run_gate_collects_each_line_the_pattern_matches_as_an_opaque_id(tmp_path: Path) -> None:
    command = "printf 'ok 1\\n--- FAIL: TestA (0s)\\n--- FAIL: pkg/TestB::x[1] (0s)\\n'; exit 1"
    run = gates.run_gate(command, tmp_path, 10, None, failing_pattern=FAILING)
    assert run.failing == frozenset({"TestA", "pkg/TestB::x[1]"})


def test_run_gate_with_a_pattern_that_captures_nothing_is_unattributable(tmp_path: Path) -> None:
    run = gates.run_gate(
        "echo FAIL; exit 1", tmp_path, 10, None, failing_pattern=r"FAIL(?: (\S+))?"
    )
    assert run.failing is None


def test_run_gate_with_a_report_and_a_pattern_reads_both(tmp_path: Path) -> None:
    report = '<testsuite><testcase classname="s" name="a"><failure/></testcase></testsuite>'
    command = f"printf '%s' '{report}' > report.xml; echo '--- FAIL: b'; exit 1"
    run = gates.run_gate(command, tmp_path, 10, "report.xml", failing_pattern=FAILING)
    assert run.failing == frozenset({"s::a", "b"})


@pytest.mark.parametrize(
    ("gate", "names"),
    [
        (Gate(command="make"), False),
        (Gate(command="make", failing_pattern=FAILING), True),
        (Gate(command="make", junit="out/*.xml"), True),
    ],
)
def test_a_gate_names_its_failures_only_by_a_report_or_a_pattern(gate: Gate, names: bool) -> None:
    assert gate.names_failures() is names


@pytest.mark.parametrize("pattern", ["FAIL", r"(\w+) (\w+)", "(unclosed"])
def test_a_failing_pattern_without_exactly_one_group_is_refused(pattern: str) -> None:
    with pytest.raises(ValueError, match="failing_pattern"):
        Gate(command="make test", failing_pattern=pattern)
