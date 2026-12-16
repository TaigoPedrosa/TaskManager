from pathlib import Path

import pytest
from lifecycle_estate import add, commit, gated, stored
from support.owned import proved, tok
from template_claims import claims_on

from taskmanager.core.enums import LedgerCommand, NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Status
from taskmanager.engine import selection
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ModelsConfig
from taskmanager.engine.routing import model_for

MODELS = ModelsConfig(default="cfg-default", merge="cfg-merge", strong=["big-1", "big-2"])
MIGRATION = "migrations/0001_init.py"


def node(kind: NodeKind, models: list[str]) -> Node:
    return Node(id="N1", kind=kind, title="N1", acceptable_models=models)


@pytest.mark.parametrize(
    ("kind", "sensitive", "expected"),
    [
        (NodeKind.TASK, False, "small"),
        (NodeKind.TASK, True, "big-1"),
        (NodeKind.SPEC, False, "big-1"),
        (NodeKind.PLAN, False, "big-1"),
    ],
)
def test_a_sensitive_node_and_a_container_are_reviewed_on_the_first_strong_model(
    kind: NodeKind, sensitive: bool, expected: str
) -> None:
    built = node(kind, ["small", "mid"])
    assert model_for(Action.REVIEW, built, 0, MODELS, sensitive=sensitive) == expected


def test_a_review_model_the_node_lists_wins_over_sensitivity() -> None:
    built = node(NodeKind.TASK, ["small"]).model_copy(
        update={"frontmatter": {"review_models": ["rev-a"]}}
    )
    assert model_for(Action.REVIEW, built, 0, MODELS, sensitive=True) == "rev-a"


def sensitive_estate(estate: Path) -> Claims:
    config = gated("api").model_copy(update={"models": ModelsConfig(strong=["big-1"])})
    return claims_on(estate, config=config)


def review_route(claims: Claims, node_id: str) -> str:
    found, _ = selection.candidates(
        claims.snapshots.build(), None, models=claims.config.models, next_step=claims.next_step
    )
    [candidate] = [c for c in found if c.node.id == node_id]
    assert candidate.action == Action.REVIEW
    return candidate.model


def test_a_sensitive_task_and_a_spec_are_offered_their_review_on_the_strong_model(
    estate: Path,
) -> None:
    claims = sensitive_estate(estate)
    add(claims, "T1", status=Status.IMPLEMENTED, models=["small"])
    add(claims, "T2", status=Status.IMPLEMENTED, models=["small"])
    claims.ops.update_node("T1", frontmatter_set={"sensitive": "crypto"})
    add(claims, "S1", NodeKind.SPEC, status=Status.IMPLEMENTED, review=True, models=["small"])

    assert review_route(claims, "T1") == "big-1"
    assert review_route(claims, "T2") == "small"
    assert claims.next_step(stored(claims, "S1"), claims.snapshots.build()) == (
        Action.REVIEW,
        "big-1",
    )


def test_a_claim_of_a_sensitive_review_names_the_strong_model(estate: Path) -> None:
    claims = sensitive_estate(estate)
    add(claims, "T1", status=Status.IMPLEMENTED, models=["small"])
    claims.ops.update_node("T1", frontmatter_set={"sensitive": "rls"})

    started = claims.start("T1", "agent", "s1")

    assert (started.action, started.route) == (Action.REVIEW, "big-1")


def test_setting_sensitive_turns_review_and_fix_on_and_ledgers_it(estate: Path) -> None:
    claims = sensitive_estate(estate)
    add(claims, "T1", review=False, fix=False)

    changed = claims.ops.update_node("T1", frontmatter_set={"sensitive": "crypto"})

    assert (stored(claims, "T1").review, stored(claims, "T1").fix) == (True, True)
    assert changed["review"] is True
    assert changed["fix"] is True
    [event] = [
        e
        for e in claims.ops.ledger_repo.list_events("T1")
        if e.command == LedgerCommand.TASK_UPDATE.value
    ]
    assert event.payload["review"] is True
    assert event.payload["fix"] is True


def test_setting_sensitive_on_a_node_already_reviewed_changes_only_the_key(estate: Path) -> None:
    claims = sensitive_estate(estate)
    add(claims, "T1")

    changed = claims.ops.update_node("T1", frontmatter_set={"sensitive": "crypto"})

    assert set(changed) == {"frontmatter.sensitive"}


def test_a_flag_written_in_the_same_update_is_kept(estate: Path) -> None:
    claims = sensitive_estate(estate)
    add(claims, "T1", review=False, fix=False)

    claims.ops.update_node("T1", frontmatter_set={"sensitive": "crypto"}, review=False, fix=False)

    assert (stored(claims, "T1").review, stored(claims, "T1").fix) == (False, False)


def test_a_step_that_writes_a_migration_turns_review_and_fix_on_and_ledgers_it(
    estate: Path,
) -> None:
    config = gated("api").model_copy(update={"models": ModelsConfig(strong=["big-1"])})
    config.repos["api"].migrations = ["migrations/*.py"]
    claims = claims_on(estate, config=config)
    add(claims, "T1", files=["src/a.py"], review=False, fix=False)
    worktree = Path(str(claims.start("T1", "agent", "s1").worktree))
    commit(worktree, "src/a.py", "a = 1\n", "a")
    commit(worktree, MIGRATION, "m = 1\n", "migration")

    proved(claims, "T1")
    claims.complete("T1", token=tok(claims, "T1"))

    assert (stored(claims, "T1").review, stored(claims, "T1").fix) == (True, True)
    [event] = [
        e
        for e in claims.ops.ledger_repo.list_events("T1")
        if e.command == LedgerCommand.TASK_UPDATE.value
    ]
    assert event.payload == {"review": True, "fix": True}
