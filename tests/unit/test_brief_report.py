from pathlib import Path

import pytest

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.engine.gates import TAIL_CHARS
from taskmanager.engine.verification import (
    VerificationEngine,
    VerificationResult,
    brief_line,
    brief_report,
    full_report,
    result_line,
)


def row(
    passed: bool, message: str, seconds: float | None = None, cached: bool = False
) -> VerificationResult:
    return VerificationResult(
        None,
        "label",
        VerificationType.TEST_COMMAND,
        passed,
        message,
        seconds=seconds,
        cached=cached,
    )


@pytest.mark.parametrize(
    ("seconds", "cached", "line"),
    [
        (1.0, False, "PASS test_command label (1.0 s)"),
        (1.0, True, "PASS test_command label (cached, 1.0 s)"),
        (None, False, "PASS test_command label"),
    ],
)
def test_a_passed_row_is_its_header_alone(seconds: float | None, cached: bool, line: str) -> None:
    assert brief_line(row(True, "lots of output", seconds, cached)) == line


def test_a_failed_row_within_the_bound_is_its_result_line() -> None:
    failed = row(False, "x" * TAIL_CHARS, 2.0)

    assert brief_line(failed) == result_line(failed)


def test_a_longer_failed_row_keeps_its_last_lines_from_a_line_start() -> None:
    message = "\n".join(f"line {i:04d}" for i in range(1100))
    assert len(message) > 2 * TAIL_CHARS

    line = brief_line(row(False, message))

    head, _, kept = line.partition("\n")
    assert head == f"FAIL test_command label: [output cut to its last {len(kept)} characters]"
    assert message.endswith(kept)
    assert kept.startswith("line ")
    assert len(kept) <= TAIL_CHARS
    assert len(kept) > TAIL_CHARS - len("line 0000\n")


def test_a_cut_that_lands_on_a_line_start_loses_nothing() -> None:
    message = "head\n" + ("y" * 99 + "\n") * 40
    assert len(message) - len("head\n") == TAIL_CHARS

    kept = brief_line(row(False, message)).partition("\n")[2]

    assert kept == message[-TAIL_CHARS:]


def test_a_cut_with_no_line_break_keeps_the_last_characters_as_they_are() -> None:
    message = "a" * 3000 + "b" * 7000

    line = brief_line(row(False, message))

    assert (
        line
        == f"FAIL test_command label: [output cut to its last {TAIL_CHARS} characters]\n"
        + "b" * TAIL_CHARS
    )


def test_the_reports_join_one_line_per_row() -> None:
    rows = [row(True, "ok", 1.0), row(False, "boom")]

    assert brief_report(rows) == "PASS test_command label (1.0 s)\nFAIL test_command label: boom"
    assert full_report(rows) == "PASS test_command label (1.0 s): ok\nFAIL test_command label: boom"


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("echo progress; echo boom >&2; exit 1", "progress\nboom"),
        ("echo boom >&2; exit 1", "boom"),
        ("exit 1", "Test command failed with exit code 1"),
    ],
)
def test_a_test_command_keeps_both_streams(tmp_path: Path, script: str, message: str) -> None:
    check = NodeVerification(
        node_id="T1",
        verification_type=VerificationType.TEST_COMMAND,
        target_path="",
        expected_pattern=script,
    )

    assert VerificationEngine(tmp_path).verify_assertion(check).message == message
