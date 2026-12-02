from dataclasses import replace

import pytest

from taskmanager.core.lifecycle import Caps, Cycle, advance, claim, next_action, reopen, reset
from taskmanager.core.status import Action, Event, Outcome, Status

S = Status
E = Event
CAPS = Caps()
RELEASES = [E.RELEASE, E.EXPIRED, E.RELEASE_BLOCKED]


def _resume(cycle: Cycle, event: Event, caps: Caps = CAPS) -> Cycle:
    return advance(cycle, event, caps)


@pytest.mark.parametrize(
    ("cycle", "event", "resume", "outcome"),
    [
        (
            Cycle(S.REVIEWING, claimed_from=S.FIXED, fix_for=Outcome.REJECT, review_cycles=1),
            E.REJECT,
            S.REVIEWED,
            Outcome.REJECT,
        ),
        (
            Cycle(S.REVIEWING, sensitive=True, claimed_from=S.IMPLEMENTED, review_cycles=3),
            E.REJECT,
            S.REVIEWED,
            Outcome.REJECT,
        ),
        (
            Cycle(S.MERGING, claimed_from=S.FIXED, merge_attempts=3),
            E.OWN_DEFECT,
            S.REVIEWED,
            Outcome.MERGE_FAILED,
        ),
        (
            Cycle(S.MERGING, claimed_from=S.IMPLEMENTED, fix=False),
            E.OWN_DEFECT,
            S.REVIEWED,
            Outcome.MERGE_FAILED,
        ),
        (
            Cycle(S.REVIEWING, claimed_from=S.IMPLEMENTED, step_failures=2),
            E.RELEASE,
            S.IMPLEMENTED,
            None,
        ),
        (Cycle(S.IMPLEMENTING, claimed_from=S.READY, step_failures=2), E.EXPIRED, S.READY, None),
        (Cycle(S.FIXING, claimed_from=S.REVIEWED, step_failures=2), E.RELEASE, S.REVIEWED, None),
        (Cycle(S.IMPLEMENTED, step_failures=2), E.RELEASE, S.IMPLEMENTED, None),
        (Cycle(S.FIXED, step_failures=2), E.EXPIRED, S.FIXED, None),
    ],
    ids=[
        "review of a fix rejects",
        "sensitive out of rounds",
        "landing out of attempts",
        "fix-off landing",
        "stalled claimed step",
        "stalled implement",
        "stalled fix",
        "stalled job on a stable node",
        "stalled job on a fixed node",
    ],
)
def test_each_way_into_failed_stores_where_it_resumes(
    cycle: Cycle, event: Event, resume: Status, outcome: Outcome | None
) -> None:
    failed = _resume(cycle, event)
    assert failed.status == S.FAILED
    assert failed.resume_at == resume
    assert failed.outcome == (outcome or cycle.outcome)
    assert next_action(failed) == Action.INVESTIGATE


def test_a_fix_off_landed_rejection_has_no_step_after_an_investigation() -> None:
    c = Cycle(S.REVIEWING, claimed_from=S.LANDED, fix=False)
    failed = _resume(c, E.REJECT)
    assert failed.status == S.FAILED
    assert failed.resume_at is None
    assert next_action(failed) is None


def test_a_fix_off_failed_landing_is_fixed_after_its_investigation() -> None:
    failed = _resume(Cycle(S.MERGING, claimed_from=S.IMPLEMENTED, fix=False), E.OWN_DEFECT)
    investigating = claim(failed)
    back = advance(investigating, E.COMPLETE, CAPS)
    assert back.status == S.REVIEWED
    assert back.outcome == Outcome.MERGE_FAILED
    assert next_action(back) == Action.FIX


@pytest.mark.parametrize(
    ("cap", "spent", "stored"), [(0, 0, False), (1, 0, True), (1, 1, False), (2, 1, True)]
)
def test_resume_is_stored_only_while_an_investigation_is_left(
    cap: int, spent: int, stored: bool
) -> None:
    caps = Caps(investigations=cap)
    reject = Cycle(S.REVIEWING, claimed_from=S.FIXED, investigations=spent)
    landing = Cycle(S.MERGING, claimed_from=S.FIXED, merge_attempts=3, investigations=spent)
    stall = Cycle(S.FIXING, claimed_from=S.REVIEWED, step_failures=2, investigations=spent)
    job = Cycle(S.FIXED, step_failures=2, investigations=spent)
    for cycle, event in [
        (reject, E.REJECT),
        (landing, E.OWN_DEFECT),
        (stall, E.RELEASE),
        (job, E.EXPIRED),
    ]:
        failed = advance(cycle, event, caps)
        assert failed.status == S.FAILED
        assert (failed.resume_at is not None) is stored
        assert (next_action(failed) is not None) is stored


def test_a_step_below_its_failure_cap_returns_with_no_resume_point() -> None:
    back = advance(Cycle(S.FIXING, claimed_from=S.REVIEWED, step_failures=1), E.RELEASE, CAPS)
    assert back.status == S.REVIEWED
    assert back.resume_at is None


def test_claiming_the_investigation_spends_it() -> None:
    failed = Cycle(S.FAILED, resume_at=S.REVIEWED, investigations=1)
    claimed = claim(failed)
    assert claimed.status == S.INVESTIGATING
    assert claimed.claimed_from == S.FAILED
    assert claimed.investigations == 2
    assert claimed.resume_at == S.REVIEWED


def test_completing_the_investigation_returns_the_node_to_its_resume_point() -> None:
    c = Cycle(
        S.INVESTIGATING,
        claimed_from=S.FAILED,
        resume_at=S.REVIEWED,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        review_cycles=2,
        merge_attempts=4,
        step_failures=3,
        investigations=1,
    )
    back = advance(c, E.COMPLETE, CAPS)
    assert back.status == S.REVIEWED
    assert back.resume_at is None
    assert back.claimed_from is None
    assert back.step_failures == 0
    assert back.merge_attempts == 0
    assert back.outcome == Outcome.REJECT
    assert back.fix_for == Outcome.REJECT
    assert back.review_cycles == 2
    assert back.investigations == 1


@pytest.mark.parametrize("event", RELEASES)
def test_an_investigation_that_ends_without_closing_stays_spent(event: Event) -> None:
    c = Cycle(S.INVESTIGATING, claimed_from=S.FAILED, resume_at=S.REVIEWED, investigations=1)
    failed = advance(c, event, CAPS)
    assert failed.status == S.FAILED
    assert failed.resume_at is None
    assert failed.claimed_from is None
    assert next_action(failed) is None


def test_reopen_and_reset_keep_the_count_and_clear_the_resume_point() -> None:
    failed = Cycle(S.FAILED, resume_at=S.REVIEWED, investigations=1)
    assert reopen(failed, False).investigations == 1
    assert reopen(failed, False).resume_at is None
    reset_to = reset(failed, S.READY, None)
    assert reset_to.investigations == 1
    assert reset_to.resume_at is None


def test_progress_clears_a_stale_resume_point() -> None:
    c = replace(Cycle(S.IMPLEMENTING, claimed_from=S.READY), resume_at=S.REVIEWED)
    assert advance(c, E.COMPLETE, CAPS).resume_at is None
