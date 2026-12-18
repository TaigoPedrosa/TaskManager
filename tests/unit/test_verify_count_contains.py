"""A `test_command` row may require a minimum test count; a `file_contains` row matches a file's
content at the ref."""

import json
from pathlib import Path
from typing import Any

import pytest
from import_seed import seed_import
from lifecycle_estate import make_estate, on_branch, unsynced  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.lockscope import declared_paths
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import command_options
from taskmanager.db.node_repo import node_keys
from taskmanager.engine import gates
from taskmanager.engine.verification import (
    VerificationEngine,
    content_regex,
    count_failure,
    row_option_error,
)
from taskmanager.renderers.importers.verifications import VerificationParsing

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()


def counted(
    command: str, pattern: str | None = r"(\d+) passed", floor: int | None = 3
) -> NodeVerification:
    return NodeVerification(
        node_id="T",
        verification_type=VerificationType.TEST_COMMAND,
        target_path="row",
        expected_pattern=command,
        codegraph_query_json=command_options(count_pattern=pattern, min_tests=floor),
    )


def containing(pattern: str | None, path: str = "api/notes.txt") -> NodeVerification:
    return NodeVerification(
        node_id="T",
        verification_type=VerificationType.FILE_CONTAINS,
        target_path=path,
        expected_pattern=pattern,
    )


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    make_estate(tmp_path)
    return tmp_path / "estate"


def run(estate: Path, ver: NodeVerification, ref: str = "origin/main") -> Any:
    return VerificationEngine(estate).verify_assertion(ver, "api", ref)


def test_a_count_at_the_floor_passes(estate: Path) -> None:
    assert run(estate, counted("echo '3 passed in 0.1s'")).passed


def test_a_count_below_the_floor_fails_naming_both(estate: Path) -> None:
    result = run(estate, counted("echo '2 passed in 0.1s'"))

    assert not result.passed
    assert result.message == "2 tests ran, fewer than min_tests 3"


def test_the_last_match_is_the_count(estate: Path) -> None:
    assert run(estate, counted("echo '1 passed'; echo '9 passed'")).passed
    assert not run(estate, counted("echo '9 passed'; echo '1 passed'")).passed


def test_output_that_matches_no_count_fails(estate: Path) -> None:
    result = run(estate, counted("echo 'all good'"))

    assert not result.passed
    assert result.message == r"count_pattern /(\d+) passed/ read no test count from the output"


def test_a_group_that_is_no_number_fails(estate: Path) -> None:
    result = run(estate, counted("echo 'many passed'", pattern=r"(\w+) passed"))

    assert not result.passed
    assert "read no test count" in result.message


def test_the_count_is_read_from_stderr_too(estate: Path) -> None:
    assert run(estate, counted("echo '5 passed' >&2")).passed


def test_a_failing_command_keeps_its_own_failure(estate: Path) -> None:
    result = run(estate, counted("echo 'boom'; exit 1"))

    assert not result.passed
    assert result.message == "boom"


def test_a_row_without_a_floor_reads_no_count() -> None:
    plain = NodeVerification(
        node_id="T",
        verification_type=VerificationType.TEST_COMMAND,
        target_path="row",
        expected_pattern="true",
    )
    assert count_failure(plain, "0 passed") is None


def test_the_floor_and_the_pattern_make_the_row_key() -> None:
    assert counted("true").row_key != counted("true", floor=4).row_key
    assert counted("true").row_key != counted("true", pattern=r"(\d+) ok").row_key
    assert counted("true").count_pattern == r"(\d+) passed"
    assert counted("true").min_tests == 3


def test_stored_options_that_are_no_count_read_as_none() -> None:
    bad = counted("true")
    for stored in ("[1]", "not json", '{"count_pattern": 5, "min_tests": true}'):
        bad.codegraph_query_json = stored
        assert bad.count_pattern is None
        assert bad.min_tests is None


@pytest.mark.parametrize(
    ("ver", "message"),
    [
        (counted("t", pattern=None), "together, or neither"),
        (counted("t", floor=None), "together, or neither"),
        (counted("t", pattern="("), "count_pattern that is not a regex"),
        (counted("t", pattern=5), "count_pattern that is not a regex"),  # type: ignore[arg-type]
        (counted("t", pattern=r"\d+"), "0 groups, it needs exactly one"),
        (counted("t", pattern=r"(\d)(\d)"), "2 groups, it needs exactly one"),
        (counted("t", floor=0), "min_tests that is not a whole number of at least 1"),
        (counted("t", floor=True), "min_tests that is not a whole number of at least 1"),
        (counted("t", floor="3"), "min_tests that is not a whole number of at least 1"),  # type: ignore[arg-type]
        (containing(None), "has no expected_pattern"),
        (containing("("), "not a regex"),
    ],
)
def test_a_row_whose_options_cannot_judge_is_refused(ver: NodeVerification, message: str) -> None:
    refusal = row_option_error(ver)

    assert refusal is not None
    assert message in refusal


@pytest.mark.parametrize("stored", ["[1]", "not json", "{}", '{"tree": true}'])
def test_a_test_command_with_no_counting_options_is_not_refused(stored: str) -> None:
    ver = counted("true")
    ver.codegraph_query_json = stored

    assert row_option_error(ver) is None
    assert row_option_error(containing("x")) is None


def test_a_content_regex_matches_per_line() -> None:
    assert content_regex("^b$").search("a\nb\nc")


def test_file_contains_reads_the_file_at_the_ref(estate: Path) -> None:
    repo = estate / "api"
    on_branch(repo, "feat", "notes.txt", "alpha\nbeta\n")

    assert run(estate, containing("^beta$"), "feat").passed
    miss = run(estate, containing("gamma"), "feat")
    assert not miss.passed
    assert "does not match /gamma/" in miss.message
    assert not run(estate, containing("beta"), "origin/main").passed


def test_file_contains_fails_on_a_missing_file_and_a_bad_pattern(estate: Path) -> None:
    missing = run(estate, containing("x", "api/absent.txt"))
    unreadable = run(estate, containing("("))

    assert not missing.passed
    assert "does not exist" in missing.message
    assert not unreadable.passed
    assert "not a regex" in unreadable.message


def test_file_contains_without_a_repository_reads_the_working_tree(estate: Path) -> None:
    (estate / "local.txt").write_text("one\ntwo\n")
    engine = VerificationEngine(estate)

    assert engine.verify_assertion(containing("two", "local.txt")).passed
    assert not engine.verify_assertion(containing("three", "local.txt")).passed
    assert "does not exist" in engine.verify_assertion(containing("x", "gone.txt")).message
    assert "not a regex" in engine.verify_assertion(containing("(", "local.txt")).message


def test_a_file_contains_path_counts_as_declared() -> None:
    assert declared_paths(node_keys(None, [containing("x", "api/notes.txt")])) == ["api/notes.txt"]


def parse(**fields: Any) -> NodeVerification:
    raw = {"type": "test_command", "target_path": "row", "expected_pattern": "true", **fields}
    return VerificationParsing._parse_verification("T", raw)


def test_import_sets_the_count_from_its_keys() -> None:
    ver = parse(count_pattern=r"(\d+) passed", min_tests=2, tree=True)

    assert (ver.tree, ver.count_pattern, ver.min_tests) == (True, r"(\d+) passed", 2)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"min_tests": 2, "type": "file_exists"}, "min_tests set on a file_exists row"),
        ({"count_pattern": "(x)", "codegraph_query_json": "{}"}, "takes no codegraph_query_json"),
    ],
)
def test_import_refuses_counting_keys_that_cannot_hold(
    fields: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse(**fields)


def document(**row_fields: Any) -> dict[str, Any]:
    verification = {"type": "test_command", "target_path": "row", "expected_pattern": "true"}
    return {
        "spec": {"id": "S", "title": "S"},
        "plans": [
            {
                "id": "S-P",
                "title": "P",
                "tasks": [
                    {
                        "id": "S-T",
                        "title": "T",
                        "target_repo": "api",
                        "verifications": [verification | row_fields],
                    }
                ],
            }
        ],
    }


def test_a_counted_row_imports_lists_renders_and_survives_export_and_restore(
    estate: Path,
) -> None:
    seed_import(
        estate,
        document(count_pattern=r"(\d+) passed", min_tests=4),
    )
    dump = estate.parent / "dump"
    other = estate.parent / "elsewhere" / "estate"
    other.parent.mkdir()
    make_estate(other.parent)

    exported = runner.invoke(app, ["export", str(dump), "-C", str(estate)])
    restored = runner.invoke(app, ["restore", str(dump), "-C", str(other)])

    assert exported.exit_code == 0, exported.output
    assert restored.exit_code == 0, restored.output
    for root in (estate, other):
        listed = json.loads(
            runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(root)]).stdout
        )
        got = json.loads(
            runner.invoke(app, ["task", "get", "S-T", "--json", "-C", str(root)]).stdout
        )
        assert listed[0]["min_tests"] == 4
        assert listed[0]["count_pattern"] == r"(\d+) passed"
        assert got["verifications"][0]["min_tests"] == 4
        assert got["verifications"][0]["count_pattern"] == r"(\d+) passed"
    brief = runner.invoke(app, ["render", "S-T", "--view", "subagent", "-C", str(estate)]).stdout
    assert r"(at least 4 tests, counted by (\d+) passed)" in brief
    table = runner.invoke(app, ["verify", "list", "S-T", "-C", str(estate)], env={"COLUMNS": "300"})
    assert "Min tests" in table.stdout


def test_verify_add_stores_a_counted_row_and_a_file_contains_row(estate: Path) -> None:
    seed_import(estate, document())

    def add_row(*args: str) -> Any:
        return runner.invoke(app, ["verify", "add", "S-T", *args, "-C", str(estate)])

    counted_row = add_row(
        "--type",
        "test_command",
        "--target",
        "t",
        "--pattern",
        "true",
        "--count-pattern",
        r"(\d+) passed",
        "--min-tests",
        "2",
    )
    contains_row = add_row(
        "--type", "file_contains", "--target", "api/README.md", "--pattern", "^#"
    )

    assert counted_row.exit_code == 0, counted_row.output
    assert contains_row.exit_code == 0, contains_row.output
    rows = json.loads(
        runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(estate)]).stdout
    )
    assert [r["min_tests"] for r in rows] == [None, 2, None]
    assert rows[2]["type"] == "file_contains"


@pytest.mark.parametrize(
    "args",
    [
        ["--type", "test_command", "--target", "t", "--pattern", "x", "--min-tests", "2"],
        [
            "--type",
            "test_command",
            "--target",
            "t",
            "--pattern",
            "x",
            "--count-pattern",
            r"\d+",
            "--min-tests",
            "2",
        ],
        ["--type", "file_contains", "--target", "api/README.md", "--pattern", "("],
    ],
)
def test_verify_add_refuses_a_row_that_cannot_judge(estate: Path, args: list[str]) -> None:
    seed_import(estate, document())

    refused = runner.invoke(app, ["verify", "add", "S-T", *args, "-C", str(estate)])

    assert refused.exit_code != 0
    rows = json.loads(
        runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(estate)]).stdout
    )
    assert len(rows) == 1


@pytest.mark.parametrize(
    "args",
    [
        ["--type", "file_exists", "--target", "README.md", "--min-tests", "2"],
        [
            "--type",
            "test_command",
            "--target",
            "t",
            "--pattern",
            "x",
            "--count-pattern",
            "(x)",
            "--query-json",
            "{}",
        ],
    ],
)
def test_verify_add_refuses_counting_options_on_other_rows(estate: Path, args: list[str]) -> None:
    seed_import(estate, document())

    refused = runner.invoke(app, ["verify", "add", "S-T", *args, "-C", str(estate)])

    assert refused.exit_code == 1


def test_an_anchored_count_pattern_reads_the_tap_pass_line(estate: Path) -> None:
    pattern = r"^# pass (\d+)"
    tap = "echo 'ok 1 - a'; echo 'ok 2 - b'; echo 'ok 3 - c'; echo '# tests 3'; echo '# pass {n}'"

    assert run(estate, counted(tap.format(n=3), pattern, 2)).passed
    failed = run(estate, counted(tap.format(n=1), pattern, 2))
    assert not failed.passed
    assert failed.message == "1 tests ran, fewer than min_tests 2"


def test_an_anchored_tests_ran_reads_its_line_in_the_gate_output(tmp_path: Path) -> None:
    run_ = gates.run_gate(
        "echo collecting; echo '7 passed in 1.2s'", tmp_path, 10, None, r"^(\d+) passed"
    )

    assert (run_.exit_code, run_.no_tests, run_.tests_ran) == (0, None, 7)
