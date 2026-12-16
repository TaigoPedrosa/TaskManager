import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    commit,
    git,
    make_estate,
    on_branch,
    stored,
    unsynced,  # noqa: F401
)

from taskmanager.core.models import Job, Lease
from taskmanager.core.status import Action, JobKind, JobState, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")

LOCKED = sqlite3.OperationalError("database is locked")


def merge_estate(tmp_path: Path) -> Claims:
    gate = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", timeout=60)
    claims = make_estate(
        tmp_path, config=ProjectConfig(repos={"api": RepoConfig(push=True, gates={"main": gate})})
    )
    attach_landing(claims)
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(claims.root / "api", "tm/T1", "feature.py", "x = 1\n")
    return claims


def raising(error: Exception) -> Callable[..., None]:
    def raise_it(*_a: object, **_k: object) -> None:
        raise error

    return raise_it


def test_a_merge_claim_whose_land_job_insert_is_locked_is_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = merge_estate(tmp_path)
    monkeypatch.setattr(claims.jobs, "create", raising(LOCKED))

    with pytest.raises(OperationError, match="claim of T1 undone: database is locked"):
        claims.start("T1", "merger", "s1")

    assert stored(claims, "T1").status == Status.REVIEWED
    assert claims.runtime.get_lease("T1") is None
    assert claims.jobs.for_node("T1") == []


def test_a_granted_claim_whose_unreserve_is_locked_still_prints_its_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claims = merge_estate(tmp_path)
    monkeypatch.setattr(claims.runtime, "unreserve", raising(LOCKED))

    result = claims.start("T1", "merger", "s1")

    assert result.action == Action.MERGE
    assert result.job is not None
    assert claims.runtime.get_lease("T1") is not None
    assert (
        "could not delete the reservation of T1: database is locked; it lapses on its own"
        in capsys.readouterr().err
    )


def test_a_refused_claim_whose_unreserve_is_locked_raises_the_claims_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = merge_estate(tmp_path)
    monkeypatch.setattr(claims.runtime, "unreserve", raising(LOCKED))
    monkeypatch.setattr(claims.runtime, "claim", raising(OperationError("claim refused", 409)))

    with pytest.raises(OperationError, match="claim refused"):
        claims.start("T1", "merger", "s1")


def test_a_failed_undo_names_the_claims_error_and_the_lease_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = merge_estate(tmp_path)
    monkeypatch.setattr(claims.jobs, "create", raising(LOCKED))
    monkeypatch.setattr(claims, "_unclaim", raising(sqlite3.OperationalError("disk I/O error")))
    token_holder: list[str] = []
    real_claim = claims.runtime.claim

    def claim(lease: Lease, *args: Any) -> bool:
        token_holder.append(lease.token)
        return real_claim(lease, *args)

    monkeypatch.setattr(claims.runtime, "claim", claim)

    with pytest.raises(OperationError) as raised:
        claims.start("T1", "merger", "s1")

    message = str(raised.value)
    assert "claim of T1 failed: database is locked" in message
    assert "undoing it failed too (disk I/O error)" in message
    assert f"tm task release T1 --agent merger --token {token_holder[0]}" in message


def test_a_claim_whose_worktree_record_is_locked_is_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1", files=["src/a.py"])
    monkeypatch.setattr(claims.runtime, "set_worktree", raising(LOCKED))

    with pytest.raises(OperationError, match="database is locked"):
        claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt")

    assert stored(claims, "T1").status == Status.READY
    assert claims.runtime.get_lease("T1") is None


def test_a_landing_whose_branch_lock_release_is_locked_keeps_its_own_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claims = make_estate(tmp_path)
    landing = attach_landing(claims)
    repo = claims.root / "api"
    tree = tmp_path / "f1"
    git(repo, "worktree", "add", "-q", "-b", "f1", str(tree), "main")
    commit(tree, "a.txt", "f1\n", "f1")
    add(claims, "T1", status=Status.MERGING, claimed_from=Status.REVIEWED)
    job = claims.jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T1",
            repo="api",
            target="main",
            step="push",
            worktree=str(tree),
            result={"base_sha": gitops.rev_parse(repo, "main")},
        )
    )
    monkeypatch.setattr(claims.jobs, "release_branch", raising(LOCKED))
    monkeypatch.setattr(
        gitops, "push", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", "")
    )

    assert landing._move_branch(job, tree, "pushed", "merge", "checks") == "pushed"
    assert "could not release the lock on api main held by" in capsys.readouterr().err

    monkeypatch.setattr(gitops, "push", raising(RuntimeError("push crashed")))
    with pytest.raises(RuntimeError, match="push crashed"):
        landing._move_branch(job, tree, "pushed", "merge", "checks")

    assert claims.jobs.get(job.id).state == JobState.RUNNING  # type: ignore[union-attr]
