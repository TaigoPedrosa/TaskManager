"""A landing runs the node's verifications once, on the merge tree, before any target moves."""

from pathlib import Path

import pytest
from lifecycle_estate import add, branch_at, git, stored, unsynced  # noqa: F401
from test_landing import TRUE, estate_with, land, reviewed_task, verification

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import JobState, Status
from taskmanager.db.schema import MIGRATED_PROOF

pytestmark = pytest.mark.usefixtures("unsynced")


def counting(claims: object, log: Path) -> None:
    claims.nodes.add_verification(  # type: ignore[attr-defined]
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="counts its runs",
            expected_pattern=f"echo run >> {log}",
        )
    )


def test_a_top_landing_whose_verification_is_red_never_moves_the_target(tmp_path: Path) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    reviewed_task(claims)
    verification(claims, "T1", "api/missing.py")
    before = git(api, "ls-remote", "origin", "refs/heads/main")

    assert land(claims, landing)[1] == JobState.OWN_DEFECT

    assert git(api, "ls-remote", "origin", "refs/heads/main") == before


def test_a_top_landing_whose_verification_is_green_moves_the_target(tmp_path: Path) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    reviewed_task(claims)
    verification(claims, "T1", "api/feature.py")

    assert land(claims, landing)[1] == JobState.SUCCEEDED

    assert git(api, "show", "origin/main:feature.py") == "x = 1"
    assert stored(claims, "T1").status == Status.COMPLETED


def test_a_landing_runs_its_verifications_once_and_stores_the_run_as_the_landings(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    reviewed_task(claims)
    log = tmp_path / "runs.log"
    counting(claims, log)

    assert land(claims, landing)[1] == JobState.SUCCEEDED

    assert log.read_text().split() == ["run"]
    ran = [r for r in claims.nodes.get_verification_results("T1") if r.ran_by != MIGRATED_PROOF]
    assert [r.row_key for r in ran] == [v.row_key for v in claims.nodes.get_verifications("T1")]
    assert all(r.passed for r in ran)


def test_a_red_verification_stops_the_landing_before_its_gate_runs(tmp_path: Path) -> None:
    log = tmp_path / "gate.log"
    gate = TRUE.model_copy(update={"command": f"echo gate >> {log}"})
    claims, landing = estate_with(tmp_path, gate)
    reviewed_task(claims)
    verification(claims, "T1", "api/missing.py")

    assert land(claims, landing)[1] == JobState.OWN_DEFECT

    assert not log.exists()


def test_a_branch_already_on_its_target_lands_without_running_its_verifications(
    tmp_path: Path,
) -> None:
    claims, landing = estate_with(tmp_path, TRUE)
    api = claims.root / "api"
    reviewed_task(claims)
    killed = tmp_path / "killed"
    git(api, "worktree", "add", "-q", "--detach", str(killed), "origin/main")
    git(killed, "merge", "-q", "--no-ff", "-m", "merge(T1): land tm/T1 on main", "tm/T1")
    git(killed, "push", "-q", "origin", "HEAD:main")
    log = tmp_path / "runs.log"
    counting(claims, log)

    assert land(claims, landing)[1] == JobState.SUCCEEDED

    assert not log.exists()
