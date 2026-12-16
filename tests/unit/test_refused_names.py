import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def tm(root: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "-C", str(root)], env={"COLUMNS": "300"})
    return result.exit_code, " ".join(result.output.split())


@pytest.fixture
def root(estate: Path) -> Path:
    for path in (estate, estate / "api"):
        subprocess.run(["git", "init", "-q", str(path)], check=True)
    (estate / "notes").mkdir()
    assert tm(estate, "spec", "add", "S", "--slug", "S")[0] == 0
    assert tm(estate, "plan", "add", "P", "--spec", "S", "--slug", "P")[0] == 0
    return estate


def test_land_order_names_the_repositories_it_accepts(root: Path) -> None:
    code, out = tm(root, "task", "update", "S-P", "--merge-order", "api,.")
    assert code == 0, out


@pytest.mark.parametrize("name", ["web", "notes", "../outside"])
def test_land_order_refuses_a_name_that_is_no_working_tree_and_names_the_ones_that_are(
    root: Path, name: str
) -> None:
    code, out = tm(root, "task", "update", "S-P", "--merge-order", f"api,{name}")
    assert code == 1
    assert f"merge_order names '{name}', not a git working tree" in out
    assert "(repositories there: ., api)" in out
    code, out = tm(root, "task", "get", "S-P", "--yaml")
    assert "merge_order: []" in out or "merge_order" not in out


def test_land_order_keeps_a_name_already_stored(root: Path) -> None:
    assert tm(root, "task", "update", "S-P", "--merge-order", "api")[0] == 0
    (root / "api" / ".git").rename(root / "api" / ".gone")
    code, out = tm(root, "task", "update", "S-P", "--merge-order", "api", "--priority", "40")
    assert code == 0, out


@pytest.mark.parametrize("branch", ["release/0.4", "fix/login_timeout-2", "v1.2"])
def test_spec_add_takes_a_land_on_of_allowed_characters(root: Path, branch: str) -> None:
    code, out = tm(root, "spec", "add", "T", "--slug", "T", "--merge-on", branch)
    assert code == 0, out


@pytest.mark.parametrize("branch", ["a b", "a$b", "a;b", "a'b", "a&b", "a#b", "a(b", ""])
def test_spec_add_refuses_a_land_on_outside_the_allowed_characters(root: Path, branch: str) -> None:
    code, out = tm(root, "spec", "add", "T", "--slug", "T", "--merge-on", branch)
    assert code == 1
    assert "letters, digits, `.`, `_`, `/` and `-`" in out
    assert tm(root, "task", "get", "T")[0] == 1


def test_task_update_set_land_on_refuses_a_character_tm_wave_cannot_quote(root: Path) -> None:
    code, out = tm(root, "task", "update", "S", "--set", "merge_on=release$x")
    assert code == 1
    assert "letters, digits, `.`, `_`, `/` and `-`" in out
    code, out = tm(root, "task", "update", "S", "--set", "merge_on=release/0.5")
    assert code == 0, out


def test_import_refuses_a_land_on_outside_the_allowed_characters(root: Path) -> None:
    doc = root.parent / "doc.json"
    doc.write_text(
        json.dumps({"spec": {"id": "Q", "title": "Q", "frontmatter": {"merge_on": "a;b"}}})
    )
    code, out = tm(root, "import", "-f", str(doc))
    assert code == 1
    assert "letters, digits, `.`, `_`, `/` and `-`" in out


def test_restore_keeps_a_land_order_naming_a_repository_the_estate_lacks(
    root: Path, tmp_path: Path
) -> None:
    assert tm(root, "task", "update", "S-P", "--merge-order", "api")[0] == 0
    out = tmp_path / "export"
    assert tm(root, "export", str(out))[0] == 0
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert tm(fresh, "init")[0] == 0
    code, text = tm(fresh, "restore", str(out))
    assert code == 0, text
    assert "merge_order: - api" in tm(fresh, "task", "get", "S-P", "--yaml")[1]


@pytest.mark.parametrize(("order", "code"), [(["api"], 0), (["web"], 1)])
def test_import_checks_the_land_order_of_a_new_plan(
    root: Path, order: list[str], code: int
) -> None:
    doc = root.parent / "plan.json"
    doc.write_text(
        json.dumps(
            {
                "spec": {"id": "Q", "title": "Q"},
                "plans": [{"id": "QP", "title": "QP", "merge_order": order}],
            }
        )
    )
    assert tm(root, "import", "-f", str(doc))[0] == code
