"""An implement or fix closes only when every row its landing runs passed at the branch tip, and
an implement only when its branch carries a commit its target lacks."""

from pathlib import Path

import pytest
from lifecycle_estate import add, commit, gated, prove, stored
from support.owned import tok
from template_claims import claims_on

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.status import FindingState, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError


def started(estate: Path, target: str = "src/a.py") -> tuple[Claims, Path]:
    claims = claims_on(estate, config=gated("api"))
    add(claims, "T1", files=["src/a.py"], checks=False)
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path=target
        )
    )
    prove(claims.nodes, "T1")
    worktree = claims.start("T1", "agent", "s1").worktree
    assert worktree is not None
    return claims, Path(worktree)


def refused(claims: Claims) -> OperationError:
    with pytest.raises(OperationError) as error:
        claims.complete("T1", token=tok(claims, "T1"))
    assert error.value.status_code == 409
    assert stored(claims, "T1").status == Status.IMPLEMENTING
    return error.value


def test_a_row_never_run_refuses_the_close_naming_it_and_the_command_that_runs_it(
    estate: Path,
) -> None:
    claims, worktree = started(estate)
    commit(worktree, "src/a.py", "a = 1\n", "a")

    message = str(refused(claims))

    assert "T1 #1 file_exists src/a.py" in message
    assert "tm verify run T1 --ref tm/T1" in message


def test_a_passing_run_at_the_tip_lets_the_close_through(estate: Path) -> None:
    claims, worktree = started(estate)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    assert claims.verify("T1", "tm/T1").passed

    assert claims.complete("T1", token=tok(claims, "T1")) == Status.IMPLEMENTED


def test_a_red_run_at_the_tip_refuses_the_close(estate: Path) -> None:
    claims, worktree = started(estate, target="src/missing.py")
    commit(worktree, "src/a.py", "a = 1\n", "a")
    assert not claims.verify("T1", "tm/T1").passed

    assert "src/missing.py" in str(refused(claims))


def test_a_result_at_an_older_sha_does_not_count(estate: Path) -> None:
    claims, worktree = started(estate)
    commit(worktree, "src/a.py", "a = 1\n", "a")
    assert claims.verify("T1", "tm/T1").passed
    commit(worktree, "src/a.py", "a = 2\n", "again")

    assert "tm verify run T1 --ref tm/T1" in str(refused(claims))


def test_an_implement_whose_branch_carries_no_commit_is_refused_whatever_its_rows_say(
    estate: Path,
) -> None:
    claims, _ = started(estate, target="README.md")
    assert claims.verify("T1", "tm/T1").passed
    commit(estate / "api", "src/a.py", "a = 1\n", "in the project's checkout")

    message = str(refused(claims))

    assert "tm/T1" in message
    assert "carries no commit its target lacks" in message
    assert "inside the claim's worktree" in message


def test_a_fix_whose_findings_are_all_disputed_closes_with_no_commit(estate: Path) -> None:
    claims = claims_on(estate, config=gated("api"))
    add(claims, "T1", status=Status.IMPLEMENTED, files=["src/a.py"], checks=False)
    claims.start("T1", "reviewer", "s1")
    claims.add_finding("T1", Severity.BLOCKING, "src/a.py:1", "wrong", token=tok(claims, "T1"))
    claims.review("T1", approve=False, token=tok(claims, "T1"))
    claims.start("T1", "fixer", "s1")
    claims.answer_finding("T1", 1, FindingState.DISPUTED, "evidence", token=tok(claims, "T1"))

    assert claims.complete("T1", token=tok(claims, "T1")) == Status.FIXED


def test_a_fix_is_held_to_the_rows_at_the_tip(estate: Path) -> None:
    claims = claims_on(estate, config=gated("api"))
    add(claims, "T1", status=Status.IMPLEMENTED, files=["src/a.py"], checks=False)
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path="README.md"
        )
    )
    claims.start("T1", "reviewer", "s1")
    claims.add_finding("T1", Severity.BLOCKING, "src/a.py:1", "wrong", token=tok(claims, "T1"))
    claims.review("T1", approve=False, token=tok(claims, "T1"))
    claims.start("T1", "fixer", "s1")
    claims.answer_finding("T1", 1, FindingState.DISPUTED, "evidence", token=tok(claims, "T1"))

    with pytest.raises(OperationError, match="tm verify run T1 --ref tm/T1"):
        claims.complete("T1", token=tok(claims, "T1"))
    assert stored(claims, "T1").status == Status.FIXING
