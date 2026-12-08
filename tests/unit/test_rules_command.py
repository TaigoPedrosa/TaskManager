from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from taskmanager.cli.main import app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def tm_ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


@pytest.fixture(name="node")
def node_fixture(estate: Path) -> str:
    tm_ok(estate, "spec", "add", "S", "--slug", "S1")
    tm_ok(estate, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm_ok(
        estate,
        *("task", "add", "T", "--plan", "S1-P1", "--slug", "T1"),
        *("--set", 'declared_files=["src/app/api/routes.py", "docs/guide.md"]'),
    )
    return "S1-P1-T1"


def rule(directory: Path, name: str, head: str | None) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{head}\n---\nbody\n" if head is not None else "body\n")
    return path


def test_rules_lists_the_files_whose_globs_match_and_the_unscoped_ones_and_none_other(
    estate: Path, node: str, tmp_path: Path
) -> None:
    rules = tmp_path / "rules"
    hit_list = rule(rules, "a-list.md", 'paths:\n  - "src/**/*.py"\n  - "nothing/*"')
    hit_str = rule(rules, "b-str.md", 'paths: "docs/*.md"')
    plain = rule(rules, "c-plain.md", None)
    no_paths = rule(rules, "d-no-paths.md", "name: x")
    empty_paths = rule(rules, "e-empty.md", "paths: []")
    broken = rule(rules, "f-broken.md", "paths: [")
    not_a_map = rule(rules, "g-list.md", "- a")
    unclosed = rules / "h-unclosed.md"
    unclosed.write_text("---\npaths: x\nbody\n")
    nested = rule(rules, "sub/i.md", 'paths:\n  - "src/**"')
    rule(rules, "miss-list.md", 'paths:\n  - "web/**/*.ts"')
    rule(rules, "miss-str.md", 'paths: "tests/*.py"')
    (rules / "notes.txt").write_text("not a rule")

    res = tm_ok(estate, "rules", node, "--dir", str(rules))

    assert res.stdout.splitlines() == [
        str(p)
        for p in (
            hit_list,
            hit_str,
            plain,
            no_paths,
            empty_paths,
            broken,
            not_a_map,
            unclosed,
            nested,
        )
    ]


def test_rules_of_a_node_without_declared_files_lists_only_the_unscoped(
    estate: Path, tmp_path: Path
) -> None:
    tm_ok(estate, "spec", "add", "S", "--slug", "S1")
    tm_ok(estate, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm_ok(estate, "task", "add", "T", "--plan", "S1-P1", "--slug", "T2")
    rules = tmp_path / "rules"
    rule(rules, "scoped.md", 'paths: "**"')
    plain = rule(rules, "plain.md", None)

    res = tm_ok(estate, "rules", "S1-P1-T2", "--dir", str(rules))

    assert res.stdout.splitlines() == [str(plain)]


def test_rules_refuses_a_missing_node(estate: Path, tmp_path: Path) -> None:
    res = tm(estate, "rules", "NOPE", "--dir", str(tmp_path))
    assert res.exit_code == 1
    assert "Node 'NOPE' not found" in res.output


def test_rules_refuses_a_directory_that_does_not_exist(
    estate: Path, node: str, tmp_path: Path
) -> None:
    res = tm(estate, "rules", node, "--dir", str(tmp_path / "absent"))
    assert res.exit_code == 1
    assert "is not a directory" in res.output
