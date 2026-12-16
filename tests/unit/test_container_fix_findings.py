"""A container's fix answers the open findings of its completed children, which its brief lists
as its own."""

from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    branch_at,
    commit,
    gated,
    make_estate,
    stored,
    unsynced,  # noqa: F401
)
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Finding
from taskmanager.core.status import FindingState, Merge, Outcome, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult

pytestmark = pytest.mark.usefixtures("unsynced")


def estate(tmp_path: Path) -> Claims:
    """Plan P reviewed and rejected on its branch, with child C completed while its finding #1
    stayed open."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    branch_at(claims.root / "api", "tm/P")
    add(claims, "C", parent="P", merge=Merge.PARENT, status=Status.DONE)
    claims.nodes.add_finding(
        Finding(node_id="C", severity=Severity.BLOCKING, at="api/a.py:f", breaks="it breaks")
    )
    claims.nodes.add_finding(
        Finding(node_id="P", severity=Severity.BLOCKING, at="api/b.py:g", breaks="its own")
    )
    return claims


def fixing(claims: Claims) -> ClaimResult:
    return claims.start("P", "fixer", "s1")


def answer(claims: Claims, verb: str, node_id: str, flag: str, value: str, **who: str) -> object:
    flags = who or {"--agent": "fixer"}
    argv = ["finding", verb, node_id, "1", flag, value, "-C", str(claims.root)]
    for key, val in flags.items():
        argv += [key, val]
    return CliRunner().invoke(cli_app, argv)


def state(claims: Claims, node_id: str = "C") -> FindingState:
    return claims.nodes.get_findings(node_id)[0].state


def test_the_fix_of_a_container_closes_the_open_finding_of_its_completed_child(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    started = fixing(claims)
    sha = commit(Path(started.worktrees["api"]), "api/a.py", "fixed\n", "fix")

    done = answer(claims, "close", "C", "--commit", sha, **{"--token": started.token})

    assert (done.exit_code, state(claims)) == (0, FindingState.CLOSED), done.output


def test_the_fix_of_a_container_disputes_the_open_finding_of_its_completed_child(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    started = fixing(claims)

    done = answer(claims, "dispute", "C", "--evidence", "read it", **{"--token": started.token})

    assert (done.exit_code, state(claims)) == (0, FindingState.DISPUTED), done.output


def test_a_dispute_of_a_completed_childs_finding_carries_evidence(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    started = fixing(claims)

    done = answer(claims, "dispute", "C", "--evidence", " ", **{"--token": started.token})

    assert (done.exit_code, state(claims)) == (1, FindingState.OPEN), done.output


def test_another_claims_token_answers_nothing_of_a_completed_child(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    fixing(claims)

    done = answer(claims, "dispute", "C", "--evidence", "x", **{"--token": "stale"})

    assert (done.exit_code, state(claims)) == (1, FindingState.OPEN), done.output


def test_a_completed_childs_finding_waits_for_the_fix_of_its_container(tmp_path: Path) -> None:
    claims = estate(tmp_path)

    done = answer(claims, "dispute", "C", "--evidence", "x")

    assert (done.exit_code, state(claims)) == (1, FindingState.OPEN), done.output


def test_a_container_that_is_not_a_fix_answers_nothing_of_a_completed_child(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    claims.nodes.save_node(
        stored(claims, "P").model_copy(
            update={"status": Status.FIXING, "claimed_from": Status.REVIEWED}
        )
    )

    done = answer(claims, "dispute", "C", "--evidence", "x")

    assert (done.exit_code, state(claims)) == (1, FindingState.OPEN), done.output


def test_a_completed_childs_finding_already_answered_is_not_answered_again(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    started = fixing(claims)
    claims.nodes.answer_finding("C", 1, FindingState.DISPUTED, "earlier")

    done = answer(claims, "dispute", "C", "--evidence", "x", **{"--token": started.token})

    assert done.exit_code == 1, done.output


def test_a_completed_child_waiting_on_a_container_not_in_a_fix_is_answered_by_no_one(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)

    done = answer(claims, "dispute", "C", "--evidence", "x", **{"--agent": "fixer"})

    assert (done.exit_code, state(claims)) == (1, FindingState.OPEN), done.output
