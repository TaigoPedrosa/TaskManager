from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    branch_at,
    git,
    make_estate,
    on_branch,
    push_main,
    section,
    stored,
    unsynced,  # noqa: F401
)
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Merge, Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")


def tm(claims: Claims, *args: str) -> tuple[int, str]:
    res = CliRunner().invoke(cli_app, [*args, "-C", str(claims.root)])
    return res.exit_code, res.output


def has_branch(repo: Path, branch: str) -> bool:
    return bool(git(repo, "branch", "--list", branch))


def estate(tmp_path: Path) -> Claims:
    """S > P > (T, U, C): T and U land where S lands, C on P's branch."""
    repo = RepoConfig(
        push=True,
        gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")},
    )
    claims = make_estate(tmp_path, config=ProjectConfig(repos={"api": repo}))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S")
    add(claims, "T", parent="P", merge=Merge.SPEC)
    add(claims, "U", parent="P", merge=Merge.SPEC)
    add(claims, "C", parent="P", merge=Merge.PARENT)
    api = claims.root / "api"
    on_branch(api, "release/2", "r2.txt", "r2", base="origin/main")
    git(api, "push", "-q", "origin", "release/2:release/2")
    push_main(api, "moved.txt", "main moved on")
    git(api, "fetch", "-q", "origin")
    return claims


def test_land_on_with_new_branch_sets_the_cut_branches_aside_in_the_same_write(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")

    assert code == 0, output
    assert stored(claims, "S").frontmatter["merge_on"] == "release/2"
    assert not has_branch(api, "tm/T")
    assert has_branch(api, "tm/T@1")
    assert "retired: tm/T@1" in section(claims, "T", "merge")
    assert stored(claims, "T").status == Status.READY


def test_merge_with_new_branch_sets_that_node_s_branch_aside(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/P", "origin/release/2")
    branch_at(api, "tm/T")
    branch_at(api, "tm/U")

    code, output = tm(claims, "task", "update", "T", "--merge", "parent", "--new-branch")

    assert code == 0, output
    assert stored(claims, "T").merge == Merge.PARENT
    assert has_branch(api, "tm/T@1")
    assert has_branch(api, "tm/U")


def test_new_branch_leaves_a_branch_the_change_does_not_move_alone(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")

    code, output = tm(claims, "task", "update", "T", "--priority", "70", "--new-branch")

    assert code == 0, output
    assert has_branch(api, "tm/T")
    assert not has_branch(api, "tm/T@1")


def test_new_branch_keeps_a_branch_already_cut_from_the_new_target(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    branch_at(api, "tm/U", "origin/release/2~1")

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")

    assert code == 0, output
    assert has_branch(api, "tm/T@1")
    assert has_branch(api, "tm/U")
    assert not has_branch(api, "tm/U@1")


def test_a_change_without_new_branch_is_still_refused_under_a_cut_branch(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2")

    assert code == 1
    assert "T: its branch exists and was not cut from release/2" in output
    assert has_branch(api, "tm/T")


def test_new_branch_is_refused_while_the_node_is_in_a_step(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    claims.start("T", "worker", "w1")
    assert stored(claims, "T").status == Status.IMPLEMENTING

    code, output = tm(claims, "task", "update", "T", "--merge", "parent", "--new-branch")

    assert code == 1
    assert "T is mid-step, held by worker" in output
    assert has_branch(api, "tm/T")
    assert stored(claims, "T").merge == Merge.SPEC


def test_new_branch_is_refused_for_a_node_left_in_a_step_without_a_lease(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    claims.start("T", "worker", "w1")
    claims.runtime.release_lease("T")

    code, output = tm(claims, "task", "update", "T", "--merge", "parent", "--new-branch")

    assert code == 1
    assert "T is in a step" in output
    assert has_branch(api, "tm/T")


def test_new_branch_is_refused_when_a_node_it_moves_is_in_a_step(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    branch_at(api, "tm/U")
    claims.start("U", "worker", "w1")

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")

    assert code == 1
    assert "U: its branch exists and was not cut from release/2" in output
    assert has_branch(api, "tm/T")
    assert has_branch(api, "tm/U")
    assert "merge_on" not in stored(claims, "S").frontmatter


def test_new_branch_is_refused_for_a_node_whose_code_landed(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    landed = stored(claims, "T").model_copy(update={"status": Status.DONE})
    claims.nodes.save_node(landed)

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")

    assert code == 1
    assert "T: its branch exists and was not cut from release/2; its code has landed" in output
    assert has_branch(api, "tm/T")


def test_a_second_retirement_keeps_the_first_retired_line(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    assert tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")[0] == 0
    branch_at(api, "tm/T", "origin/release/2")

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=main", "--new-branch")

    assert code == 0, output
    assert has_branch(api, "tm/T@2")
    assert section(claims, "T", "merge").count("retired:") == 1
    assert "retired: tm/T@1" in section(claims, "T", "merge")


def test_a_branch_set_aside_comes_back_when_a_later_one_cannot_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    branch_at(api, "tm/U")
    retire = type(claims)._retire
    calls: list[str] = []

    def retire_once(self: Claims, repo: str, branch: str):  # type: ignore[no-untyped-def]
        calls.append(branch)
        if len(calls) > 1:
            raise OperationError(f"could not retire {branch}", 409)
        return retire(self, repo, branch)

    monkeypatch.setattr(type(claims), "_retire", retire_once)

    code, output = tm(claims, "task", "update", "S", "--set", "merge_on=release/2", "--new-branch")

    assert code == 1
    assert "could not retire" in output
    assert has_branch(api, "tm/T")
    assert has_branch(api, "tm/U")
    assert not has_branch(api, "tm/T@1")
    assert "merge_on" not in stored(claims, "S").frontmatter


def test_a_branch_set_aside_comes_back_when_the_write_does_not_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    api = claims.root / "api"
    branch_at(api, "tm/T")
    opened = NodeRepository.transaction
    depth = 0

    @contextmanager
    def failing(self: NodeRepository) -> Iterator[None]:
        nonlocal depth
        depth += 1
        try:
            with opened(self):
                yield
            if depth == 1 and has_branch(api, "tm/T@1"):
                raise RuntimeError("commit failed")
        finally:
            depth -= 1

    monkeypatch.setattr(NodeRepository, "transaction", failing)

    with pytest.raises(RuntimeError, match="commit failed"):
        claims.update_on_new_branch("S", frontmatter_set={"merge_on": "release/2"})

    assert has_branch(api, "tm/T")
    assert not has_branch(api, "tm/T@1")
