import pytest

from taskmanager.core.lifecycle import (
    Caps,
    Cycle,
    LifecycleError,
    advance,
    claim,
    grant_investigation,
    next_action,
)
from taskmanager.core.status import Action, Event, Outcome, Status

S = Status
CAPS = Caps()


def test_a_failed_task_owes_an_investigate_step_and_resumes_at_ready():
    failed = Cycle(S.FAILED, review_cycles=2, merge_attempts=3, step_failures=3, investigations=1)
    granted = grant_investigation(failed, False)
    assert granted.status == S.FAILED
    assert granted.claimed_from is None
    assert granted.resume_at == S.READY
    assert (granted.review_cycles, granted.merge_attempts, granted.step_failures) == (0, 0, 0)
    assert granted.investigations == 1
    assert next_action(granted) == Action.INVESTIGATE


@pytest.mark.parametrize("outcome", [Outcome.REJECT, Outcome.MERGE_FAILED])
def test_a_failed_task_owing_a_fix_resumes_at_reviewed_with_its_outcome(outcome):
    failed = Cycle(S.FAILED, fix=True, on_target=False, outcome=outcome, review_cycles=2)
    granted = grant_investigation(failed, False)
    assert granted.resume_at == S.REVIEWED
    assert granted.outcome == outcome


@pytest.mark.parametrize(("children_done", "resume"), [(True, S.IMPLEMENTED), (False, S.READY)])
def test_a_failed_container_resumes_by_its_children(children_done, resume):
    granted = grant_investigation(Cycle(S.FAILED, container=True), children_done)
    assert granted.resume_at == resume


def test_the_investigate_step_counts_one_and_completes_to_the_resume_status():
    failed = Cycle(S.FAILED, step_failures=2, merge_attempts=2, investigations=1)
    investigating = claim(grant_investigation(failed, False))
    assert investigating.status == S.INVESTIGATING
    assert investigating.investigations == 2
    done = advance(investigating, Event.COMPLETE, CAPS)
    assert (done.status, done.step_failures, done.merge_attempts) == (S.READY, 0, 0)


def test_releasing_the_investigate_step_leaves_the_node_failed_with_no_resume_point():
    investigating = claim(grant_investigation(Cycle(S.FAILED), False))
    released = advance(investigating, Event.RELEASE, CAPS)
    assert released.status == S.FAILED
    assert released.resume_at is None


@pytest.mark.parametrize("status", [S.READY, S.DEFERRED, S.ABANDONED, S.DONE])
def test_any_other_status_is_refused(status):
    with pytest.raises(LifecycleError) as raised:
        grant_investigation(Cycle(status, container=status == S.DONE), True)
    assert str(raised.value) == f"only a FAILED node is investigated; this node is {status}"
