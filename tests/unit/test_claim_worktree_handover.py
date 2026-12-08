import subprocess
from pathlib import Path

import pytest
import yaml
from support.owned import tok
from test_claims_codegraph import (  # noqa: F401
    add,
    claim,
    codegraph,
    indexed,
    make_estate,
    start,
)

from taskmanager.engine import git as gitops


def git_out(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.mark.usefixtures("codegraph")
def test_a_claim_that_seeds_the_index_keeps_it_out_of_git_status_and_lists_it_once(
    estate: Path,
) -> None:
    claims = make_estate(estate)
    indexed(claims.root / "api")
    add(claims, "T1", files=["src/a.py"])

    _lines, worktree = claim(claims, "T1")
    claims.release("T1", token=tok(claims, "T1"))
    claim(claims, "T1")

    assert (worktree / ".codegraph" / "codegraph.db").is_file()
    assert git_out(worktree, "status", "--porcelain", "--untracked-files=all") == ""
    exclude = Path(git_out(worktree, "rev-parse", "--git-path", "info/exclude").strip())
    assert exclude.read_text().splitlines().count(".codegraph/") == 1


def test_an_exclude_file_without_a_final_newline_keeps_its_last_line(tmp_path: Path) -> None:
    git_out(tmp_path, "init", "-q")
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text("*.log")

    gitops.ignore_locally(tmp_path, ".codegraph/")

    assert exclude.read_text().splitlines() == ["*.log", ".codegraph/"]


def test_a_missing_exclude_file_is_created(tmp_path: Path) -> None:
    git_out(tmp_path, "init", "-q")
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)

    gitops.ignore_locally(tmp_path, ".codegraph/")

    assert exclude.read_text().splitlines() == [".codegraph/"]


def test_a_directory_git_does_not_manage_is_left_without_an_exclude_file(tmp_path: Path) -> None:
    gitops.ignore_locally(tmp_path, ".codegraph/")

    assert list(tmp_path.iterdir()) == []


def test_a_reused_worktree_with_uncommitted_changes_names_each_path(estate: Path) -> None:
    claims = make_estate(estate)
    add(claims, "T1", files=["src/a.py"])
    _lines, worktree = claim(claims, "T1")
    (worktree / "README.md").write_text("changed\n")
    (worktree / "notes").mkdir()
    (worktree / "notes" / "one.txt").write_text("1")
    (worktree / "notes" / "two.txt").write_text("2")
    claims.release("T1", token=tok(claims, "T1"))

    again = yaml.safe_load(start(claims, "T1").output)

    assert again["uncommitted"] == {
        "api": ["README.md", "notes/one.txt", "notes/two.txt"],
    }


def test_a_renamed_file_is_named_once_by_its_new_path(estate: Path) -> None:
    claims = make_estate(estate)
    add(claims, "T1", files=["src/a.py"])
    _lines, worktree = claim(claims, "T1")
    git_out(worktree, "mv", "README.md", "MOVED.md")
    claims.release("T1", token=tok(claims, "T1"))

    again = yaml.safe_load(start(claims, "T1").output)

    assert again["uncommitted"] == {"api": ["MOVED.md"]}


def test_a_clean_worktree_prints_no_uncommitted_key(estate: Path) -> None:
    claims = make_estate(estate)
    add(claims, "T1", files=["src/a.py"])

    assert "uncommitted" not in yaml.safe_load(start(claims, "T1").output)


def test_a_directory_that_is_no_git_tree_holds_nothing_uncommitted(tmp_path: Path) -> None:
    (tmp_path / "x").write_text("x")

    assert gitops.uncommitted_paths(tmp_path) == []
