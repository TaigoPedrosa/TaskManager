"""A `tree` row runs its command with its cwd at a detached worktree of its repository at the ref."""

import json
from pathlib import Path
from typing import Any

import pytest
from import_seed import seed_import
from lifecycle_estate import git, make_estate, on_branch, unsynced  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import command_options
from taskmanager.engine.verification import VerificationEngine
from taskmanager.renderers.importers.verifications import VerificationParsing

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()


def row(command: str, *, tree: bool = True, node: str = "T") -> NodeVerification:
    return NodeVerification(
        node_id=node,
        verification_type=VerificationType.TEST_COMMAND,
        target_path="row",
        expected_pattern=command,
        codegraph_query_json=command_options(tree=tree),
    )


def trees(repo: Path) -> list[str]:
    out = git(repo, "worktree", "list", "--porcelain")
    return [line for line in out.splitlines() if line.startswith("worktree ")]


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    make_estate(tmp_path)
    return tmp_path / "estate"


def test_a_tree_row_runs_in_a_worktree_of_the_ref_with_the_ref_exported(estate: Path) -> None:
    repo = estate / "api"
    branch = on_branch(repo, "feat", "only-on-feat.txt", "x\n")
    seen = estate / "seen"
    command = f'pwd > {seen}; test -f only-on-feat.txt && test "$TM_VERIFY_REF" = feat'

    result = VerificationEngine(estate).verify_assertion(row(command), "api", "feat")

    assert result.passed, result.message
    assert Path(seen.read_text().strip()) != repo
    assert git(repo, "rev-parse", "feat") == branch


def test_a_tree_row_does_not_see_the_working_tree_of_the_repository(estate: Path) -> None:
    (estate / "api" / "untracked.txt").write_text("x\n")

    result = VerificationEngine(estate).verify_assertion(
        row("test ! -e untracked.txt && test -f README.md"), "api", "origin/main"
    )

    assert result.passed, result.message


def test_a_row_without_tree_still_runs_from_the_estate_root(estate: Path) -> None:
    seen = estate / "seen"

    result = VerificationEngine(estate).verify_assertion(
        row(f"pwd > {seen}", tree=False), "api", "origin/main"
    )

    assert result.passed, result.message
    assert Path(seen.read_text().strip()) == estate.resolve()


@pytest.mark.parametrize(
    ("command", "timeout", "passed", "timed_out"),
    [("true", 30, True, False), ("false", 30, False, False), ("sleep 30", 1, False, True)],
)
def test_the_worktree_is_removed_after_a_pass_a_failure_and_a_timeout(
    estate: Path, command: str, timeout: int, passed: bool, timed_out: bool
) -> None:
    seen = estate / "seen"

    result = VerificationEngine(estate).verify_assertion(
        row(f"pwd > {seen}; {command}"), "api", "origin/main", timeout=timeout
    )

    assert (result.passed, result.timed_out) == (passed, timed_out)
    assert not Path(seen.read_text().strip()).exists()
    assert not Path(seen.read_text().strip()).parent.exists()
    assert len(trees(estate / "api")) == 1


def test_a_tree_row_with_no_ref_fails_naming_it(estate: Path) -> None:
    result = VerificationEngine(estate).verify_assertion(row("true"), "api")

    assert not result.passed
    assert result.message == "A tree row needs a ref to check out"


def test_a_ref_that_names_no_commit_fails_naming_it_and_leaves_no_tree(estate: Path) -> None:
    result = VerificationEngine(estate).verify_assertion(row("true"), "api", "no-such-ref")

    assert not result.passed
    assert result.message.startswith("Could not check out no-such-ref in api: ")
    assert len(trees(estate / "api")) == 1


def test_verify_all_runs_each_tree_row_in_its_nodes_repository(estate: Path) -> None:
    result = VerificationEngine(estate).verify_all(
        [row("test -f README.md && ! test -d api"), row("true", tree=False)],
        repo_for_node={"T": "api"},
        ref="origin/main",
        jobs=2,
    )

    assert [r.passed for r in result] == [True, True]
    assert len(trees(estate / "api")) == 1


def test_a_tree_makes_a_different_row_key_and_only_a_test_command_has_one() -> None:
    assert row("true").row_key != row("true", tree=False).row_key
    assert row("true").tree
    assert not row("true", tree=False).tree
    other = NodeVerification(
        node_id="T",
        verification_type=VerificationType.CODEGRAPH_QUERY,
        target_path="x",
        expected_pattern="y",
        codegraph_query_json=command_options(tree=True),
    )
    assert not other.tree


def test_a_stored_options_value_that_is_not_an_object_is_not_a_tree() -> None:
    bad = row("true")
    bad.codegraph_query_json = "[1]"
    assert not bad.tree
    bad.codegraph_query_json = "not json"
    assert not bad.tree


def parse(**fields: Any) -> NodeVerification:
    raw = {"type": "test_command", "target_path": "row", "expected_pattern": "true", **fields}
    return VerificationParsing._parse_verification("T", raw)


def test_import_sets_tree_from_the_tree_key() -> None:
    assert parse(tree=True).tree
    assert not parse(tree=False).tree
    assert not parse().tree


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"tree": "yes"}, "is not true or false"),
        ({"tree": True, "type": "file_exists"}, "only a test_command takes them"),
        ({"tree": True, "codegraph_query_json": "{}"}, "takes no codegraph_query_json"),
    ],
)
def test_import_refuses_a_tree_that_cannot_hold(fields: dict[str, Any], message: str) -> None:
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


def test_a_document_row_with_tree_imports_lists_and_exports_as_a_tree(estate: Path) -> None:
    seed_import(estate, document(tree=True))

    listed = json.loads(
        runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(estate)]).stdout
    )
    got = json.loads(runner.invoke(app, ["task", "get", "S-T", "--json", "-C", str(estate)]).stdout)
    brief = runner.invoke(app, ["render", "S-T", "--view", "subagent", "-C", str(estate)]).stdout
    dump = estate.parent / "dump"
    exported = runner.invoke(app, ["export", str(dump), "-C", str(estate)])

    assert listed[0]["tree"] is True
    assert got["verifications"][0]["tree"] is True
    assert "- test_command: `row` (pattern: true) (tree)" in brief
    assert exported.exit_code == 0, exported.output
    written = "".join(f.read_text() for f in dump.glob("*.json"))
    assert json.dumps(command_options(tree=True)) in written


def test_a_restored_tree_row_is_still_a_tree(estate: Path) -> None:
    seed_import(estate, document(tree=True))
    dump = estate.parent / "dump"
    assert runner.invoke(app, ["export", str(dump), "-C", str(estate)]).exit_code == 0
    other = estate.parent / "elsewhere" / "estate"
    other.parent.mkdir()
    make_estate(other.parent)

    restored = runner.invoke(app, ["restore", str(dump), "-C", str(other)])

    assert restored.exit_code == 0, restored.output
    listed = json.loads(
        runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(other)]).stdout
    )
    assert listed[0]["tree"] is True


def test_verify_add_tree_stores_a_tree_row_and_refuses_it_on_other_rows(estate: Path) -> None:
    seed_import(estate, document())

    def add_row(*args: str) -> Any:
        return runner.invoke(app, ["verify", "add", "S-T", *args, "-C", str(estate)])

    assert (
        add_row("--type", "test_command", "--target", "t", "--pattern", "true", "--tree").exit_code
        == 0
    )
    wrong_type = add_row("--type", "file_exists", "--target", "README.md", "--tree")
    with_query = add_row(
        "--type",
        "test_command",
        "--target",
        "u",
        "--pattern",
        "true",
        "--tree",
        "--query-json",
        "{}",
    )

    assert wrong_type.exit_code == 1
    assert with_query.exit_code == 1
    rows = json.loads(
        runner.invoke(app, ["verify", "list", "S-T", "--json", "-C", str(estate)]).stdout
    )
    assert [r["tree"] for r in rows] == [False, True]
    table = runner.invoke(app, ["verify", "list", "S-T", "-C", str(estate)], env={"COLUMNS": "300"})
    assert "tree" in table.stdout
