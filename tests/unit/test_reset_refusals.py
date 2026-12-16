from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate, stored

from taskmanager.core.status import Outcome, Status
from taskmanager.engine.operations import OperationError


def test_a_reset_of_a_failed_node_is_refused_naming_reopen_and_writes_nothing(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1", status=Status.FAILED, outcome=Outcome.REJECT)

    with pytest.raises(OperationError, match="tm task reopen"):
        claims.reset("T1", Status.READY, "retry it")

    assert stored(claims, "T1").status == Status.FAILED


@pytest.mark.parametrize(
    ("to", "outcome"), [(Status.IMPLEMENTED, None), (Status.REVIEWED, Outcome.REJECT)]
)
def test_a_reset_back_into_review_is_refused_on_a_node_that_was_reviewed(
    tmp_path: Path, to: Status, outcome: Outcome | None
) -> None:
    claims = make_estate(tmp_path)
    add(
        claims,
        "T1",
        status=Status.FIXED,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        review_cycles=1,
    )

    with pytest.raises(OperationError, match="another review without a count"):
        claims.reset("T1", to, "review it again", outcome)

    assert stored(claims, "T1").status == Status.FIXED


def test_a_reset_back_into_review_is_accepted_on_a_node_never_reviewed(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T1", status=Status.READY)

    assert claims.reset("T1", Status.IMPLEMENTED, "built by hand") == Status.IMPLEMENTED
