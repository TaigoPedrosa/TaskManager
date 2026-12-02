from pathlib import Path

import pytest
from lifecycle_estate import add, commit, declare, gated, make_estate, stored

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import FindingState, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.operations import OperationError

MIGRATION = "migrations/0001_init.py"


def started(tmp_path: Path, config: ProjectConfig | None = None) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path, config=config or gated("api"))
    add(claims, "T1", files=["src/a.py"])
    worktree = claims.start("T1", "agent", "s1").worktree
    assert worktree is not None
    return claims, Path(worktree)


def test_a_step_that_commits_an_undeclared_path_cannot_close_until_it_is_declared_or_removed(
    tmp_path: Path,
) -> None:
    claims, worktree = started(tmp_path)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    commit(worktree, "build/out.bin", "x\n", "out")

    with pytest.raises(OperationError, match=r"build/out\.bin") as refused:
        claims.complete("T1")

    assert refused.value.status_code == 409
    assert "remove each from the branch" in str(refused.value)
    assert "tm task update T1 --set declared_files" in str(refused.value)
    assert stored(claims, "T1").status == Status.IMPLEMENTING
    assert claims.runtime.get_lease("T1") is not None


def test_declaring_the_path_closes_the_step(tmp_path: Path) -> None:
    claims, worktree = started(tmp_path)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    commit(worktree, "build/out.bin", "x\n", "out")
    declare(claims, "T1", "build/out.bin")

    assert claims.complete("T1") == Status.IMPLEMENTED


def test_a_path_locked_by_a_verification_target_counts_as_declared(tmp_path: Path) -> None:
    claims, worktree = started(tmp_path)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    commit(worktree, "build/out.bin", "x\n", "out")
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.FILE_EXISTS,
            target_path="build/out.bin",
        )
    )

    assert claims.complete("T1") == Status.IMPLEMENTED


def test_an_unlocked_file_and_a_migration_the_scan_declares_never_refuse_the_close(
    tmp_path: Path,
) -> None:
    config = gated("api")
    config.repos["api"].migrations = ["migrations/*.py"]
    claims, worktree = started(tmp_path, config)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    commit(worktree, "uv.lock", "lock\n", "lock")
    commit(worktree, MIGRATION, "m = 1\n", "migration")

    assert claims.complete("T1") == Status.IMPLEMENTED
    assert MIGRATION in stored(claims, "T1").frontmatter["declared_files"]


def test_a_fix_step_is_checked_like_an_implement_step(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "T1", status=Status.IMPLEMENTED, files=["src/a.py"])
    claims.start("T1", "reviewer", "s1")
    claims.add_finding("T1", Severity.BLOCKING, "src/a.py:1", "wrong")
    claims.review("T1", approve=False)
    fix = claims.start("T1", "fixer", "s1")
    assert fix.worktree is not None
    commit(Path(fix.worktree), "build/out.bin", "x\n", "out")
    claims.answer_finding("T1", 1, FindingState.DISPUTED, "evidence")

    with pytest.raises(OperationError, match=r"build/out\.bin"):
        claims.complete("T1")
    assert stored(claims, "T1").status == Status.FIXING
