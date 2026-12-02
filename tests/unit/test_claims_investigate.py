from pathlib import Path

import pytest
from lifecycle_estate import add, gated, git, make_estate, section, stored
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Finding
from taskmanager.core.status import (
    Action,
    DecisionStatus,
    FindingSource,
    FindingState,
    Outcome,
    Severity,
    Status,
)
from taskmanager.engine.claims import Blocker, Claims, DecisionSpec
from taskmanager.engine.config import ModelsConfig
from taskmanager.engine.operations import OperationError

ENDED = "its investigation ended without closing"


def estate(tmp_path: Path) -> Claims:
    config = gated("api").model_copy(update={"models": ModelsConfig(strong=["big-1"])})
    claims = make_estate(tmp_path, config=config)
    add(claims, "T1", files=["a.py"])
    return claims


def fail(claims: Claims, node_id: str = "T1") -> None:
    for _ in range(3):
        claims.start(node_id, "agent", "s1")
        claims.release(node_id)
    assert stored(claims, node_id).status == Status.FAILED


def decisions(claims: Claims, node_id: str = "T1") -> list[str]:
    return [
        dep
        for dep in claims.nodes.get_dependencies(node_id)
        if stored(claims, dep).kind == NodeKind.DECISION
        and stored(claims, dep).status == DecisionStatus.OPEN
    ]


def investigating(claims: Claims) -> Claims:
    fail(claims)
    assert claims.start("T1", "investigator", "s1").action == Action.INVESTIGATE
    return claims


def cli(claims: Claims, *args: str) -> tuple[int, str]:
    res = CliRunner().invoke(app, [*args, "-C", str(claims.root)])
    return res.exit_code, res.output


def test_a_first_failure_with_a_resume_point_opens_no_decision_and_ledgers_the_move(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    fail(claims)

    assert decisions(claims) == []
    events = [e for e in claims.ops.ledger_repo.list_events("T1") if e.command == "task release"]
    assert events[0].payload["to"] == Status.FAILED


def test_a_failed_move_with_no_step_owed_opens_the_failed_decision(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "T2", investigations=1)
    fail(claims, "T2")

    (decision,) = decisions(claims, "T2")
    assert stored(claims, decision).title == "T2 failed: abandon, or investigate?"


def test_an_investigation_released_bare_opens_the_failed_decision(tmp_path: Path) -> None:
    claims = investigating(estate(tmp_path))

    assert claims.release("T1") == Status.FAILED

    (decision,) = decisions(claims)
    assert ENDED in section(claims, decision, "context")


def test_an_expired_investigation_opens_the_failed_decision(tmp_path: Path) -> None:
    claims = investigating(estate(tmp_path))
    claims.runtime.release_lease("T1")

    claims.sweep()

    (decision,) = decisions(claims)
    assert ENDED in section(claims, decision, "context")
    assert stored(claims, "T1").status == Status.FAILED


def test_an_investigation_handing_back_leaves_only_its_own_decision(tmp_path: Path) -> None:
    claims = investigating(estate(tmp_path))
    spec = DecisionSpec(
        question="Drop the second acceptance line?",
        options=["drop|Drop it|the line cannot hold", "keep|Keep it|the owner decides later"],
        recommend="keep",
    )

    assert claims.release("T1", Blocker(decision=spec)) == Status.FAILED

    (decision,) = decisions(claims)
    assert stored(claims, decision).title == "Drop the second acceptance line?"


def test_a_failure_after_a_completed_investigation_carries_its_note_to_the_decision(
    tmp_path: Path,
) -> None:
    claims = investigating(estate(tmp_path))
    claims.add_note("T1", "the gate needs the fixture the brief never named")
    assert claims.complete("T1") == Status.READY
    fail(claims)

    (decision,) = decisions(claims)
    assert "the gate needs the fixture the brief never named" in section(
        claims, decision, "context"
    )


def test_a_claim_on_a_failed_node_starts_an_investigation_without_locks_or_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    fail(claims)

    def no_sync(*_: object) -> None:
        raise AssertionError("a failed node has nothing to sync")

    monkeypatch.setattr(Claims, "_sync_pairs", no_sync)
    worktrees = git(tmp_path / "estate" / "api", "worktree", "list")
    claim = claims.start("T1", "investigator", "s1")

    lease = claims.runtime.get_lease("T1")
    assert (claim.action, claim.model, claim.worktree, claim.worktrees) == (
        Action.INVESTIGATE,
        "big-1",
        None,
        {},
    )
    assert lease is not None and (lease.action, lease.route) == ("investigate", "big-1")
    assert claims.snapshots.build().graph_data().file_locks == []
    assert lease.worktree_path is None
    assert git(tmp_path / "estate" / "api", "worktree", "list") == worktrees
    node = stored(claims, "T1")
    assert (node.status, node.claimed_from, node.investigations) == (
        Status.INVESTIGATING,
        Status.FAILED,
        1,
    )


def test_a_note_is_accepted_from_a_node_held_at_investigating(tmp_path: Path) -> None:
    claims = investigating(estate(tmp_path))
    token = (claims.runtime.get_lease("T1") or pytest.fail("no lease")).token

    code, out = cli(claims, "note", "add", "T1", "found the cause", "--token", token)

    assert code == 0, out
    assert [n.text for n in claims.nodes.get_notes("T1")] == ["investigation: found the cause"]


def test_completing_an_investigation_returns_the_node_with_its_findings_still_open(
    tmp_path: Path,
) -> None:
    claims = estate(tmp_path)
    add(claims, "T2", status=Status.REVIEWED, outcome=Outcome.REJECT)
    claims.nodes.add_finding(
        Finding(
            node_id="T2",
            source=FindingSource.REVIEW,
            severity=Severity.BLOCKING,
            at="a.py:1",
            breaks="wrong",
        )
    )
    claims.nodes.save_node(
        stored(claims, "T2").model_copy(
            update={"status": Status.FAILED, "resume_at": Status.REVIEWED}
        )
    )
    assert claims.start("T2", "investigator", "s1").action == Action.INVESTIGATE

    assert claims.complete("T2") == Status.REVIEWED

    assert [f.state for f in claims.nodes.get_findings("T2")] == [FindingState.OPEN]
    assert claims.runtime.get_lease("T2") is None


def test_complete_superseded_by_ends_the_step_and_supersedes_the_node(tmp_path: Path) -> None:
    claims = investigating(estate(tmp_path))
    add(claims, "N1")
    add(claims, "N2")
    token = (claims.runtime.get_lease("T1") or pytest.fail("no lease")).token

    code, out = cli(claims, "task", "complete", "T1", "--token", token, "--superseded-by", "N1,N2")

    assert code == 0, out
    assert "T1 is SUPERSEDED" in out
    assert stored(claims, "T1").status == Status.SUPERSEDED
    assert claims.runtime.get_lease("T1") is None


def test_superseded_by_is_refused_outside_an_investigation(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    add(claims, "N1")
    claims.start("T1", "agent", "s1")

    with pytest.raises(OperationError):
        claims.complete("T1", superseded_by=["N1"])
    assert stored(claims, "T1").status == Status.IMPLEMENTING
