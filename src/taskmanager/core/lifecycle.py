from dataclasses import dataclass, replace

from taskmanager.core.status import EXITS, IN_STEP, STABLE, Action, Event, Outcome, Status


@dataclass(frozen=True)
class Cycle:
    status: Status
    container: bool = False
    review: bool = True
    fix: bool = True
    sensitive: bool = False
    outcome: Outcome | None = None
    fix_for: Outcome | None = None
    claimed_from: Status | None = None
    review_cycles: int = 0
    # The review in hand counted as a round when it was claimed; only REVIEWING holds it.
    review_counted: bool = False
    merge_attempts: int = 0
    step_failures: int = 0
    # Read from the node's findings, never stored on it.
    minors: bool = False
    on_target: bool = False
    investigations: int = 0
    resume_at: Status | None = None
    # A fix closed with a blocking finding disputed; only a verdict reads the dispute.
    fix_disputed: bool = False
    # It merges onto its spec's target, where no reviewed parent's branch stands between.
    onto_target: bool = True
    # A sync an agent resolved on the branch after its approve awaits a review of that merge.
    resync: bool = False


@dataclass(frozen=True)
class Caps:
    fix_rounds_task: int = 2
    fix_rounds_container: int = 3
    merge_attempts: int = 3
    step_failures: int = 3
    investigations: int = 1


class LifecycleError(ValueError):
    """A transition the stored state does not allow; the message names the state and the fix."""


_STEP_OF = {
    Action.IMPLEMENT: Status.IMPLEMENTING,
    Action.REVIEW: Status.REVIEWING,
    Action.FIX: Status.FIXING,
    Action.MERGE: Status.MERGING,
    Action.INVESTIGATE: Status.INVESTIGATING,
}
REOPENABLE = frozenset({Status.FAILED, Status.DEFERRED, Status.ABANDONED})
# Stable statuses a job's agent can still hold a lease over without a claim: a sync job runs
# for a node its claim left where it was.
_UNCLAIMED_WITH_A_JOB = STABLE - {Status.DONE, Status.FAILED}
_RESET_TARGETS = frozenset(
    {Status.READY, Status.IMPLEMENTED, Status.REVIEWED, Status.FIXED, Status.DONE}
)


def next_action(c: Cycle) -> Action | None:
    """The step a claim on `c` starts. None when no claim can start one: DONE, FAILED, an
    exit, a container at READY (its implement step is its children's work), and a node already
    in a step, whose lease or job is what an agent takes over."""
    match c.status:
        case Status.READY:
            return None if c.container else Action.IMPLEMENT
        case Status.IMPLEMENTED:
            return Action.REVIEW if c.review else Action.MERGE
        case Status.REVIEWED:
            if c.resync or (_unreviewed_container(c) and c.outcome == Outcome.MERGE_FAILED):
                return Action.REVIEW
            return _after_review(c)
        case Status.FIXED:
            # A disputed blocking finding is re-reviewed on any node; otherwise only a sensitive
            # fix is, and every other fix, and any fix of minor findings, merges as it is.
            if c.resync or c.fix_disputed or _unreviewed_container(c):
                return Action.REVIEW
            return Action.REVIEW if c.sensitive and c.fix_for != Outcome.APPROVE else Action.MERGE
        case Status.FAILED:
            return Action.INVESTIGATE if c.resume_at is not None else None
        case _:
            return None


def _after_review(c: Cycle) -> Action:
    if c.outcome == Outcome.MERGE_FAILED or (c.outcome == Outcome.REJECT and c.fix):
        return Action.FIX
    if c.outcome is None:
        raise LifecycleError("REVIEWED with no outcome: reset the node with --outcome")
    if c.outcome == Outcome.APPROVE and _minor_fix_owed(c):
        return Action.FIX
    # A rejection nobody below fixes still merges, on a parent whose own review will see it.
    return Action.MERGE


def _unreviewed_container(c: Cycle) -> bool:
    # A container merges only after its review, so one with review on that a fix or a failed
    # merge left without any review takes that review first.
    return c.container and c.review and c.review_cycles == 0


def _minor_fix_owed(c: Cycle) -> bool:
    # A container fixes the minor findings its approve left open on its own branch, before its
    # one merge. A task fixes them once its code is on its target, so they never hold its merge.
    # With fix off they stay open for the parent's review.
    return c.minors and c.fix and (c.container or c.on_target)


def resynced(c: Cycle) -> Cycle:
    """`c` once a sync an agent resolved has moved its branch: a container whose last verdict
    approves its branch takes one review of that resolution before it merges, as a pull request's
    approval is dismissed by a new commit. A clean sync, or one before any approve, changes
    nothing: the merge, or the review still ahead, reads the branch whole."""
    approved = c.status in (Status.REVIEWED, Status.FIXED) and c.outcome == Outcome.APPROVE
    return replace(c, resync=True) if c.container and approved else c


def _counted(c: Cycle, before: int) -> bool:
    """Whether the review `c` holds is a review round; `before` is the rounds counted before it.
    A review after a merge fix checks that fix; it is not another round, unless no review of a
    container has run yet. Read only at the claim, which stores the answer as `review_counted`:
    after it, a container's first review from a fix and the review of a merge fix that follows
    an approved review hold the same counters."""
    return (
        c.claimed_from == Status.IMPLEMENTED
        or (c.claimed_from == Status.FIXED and c.fix_for == Outcome.REJECT)
        or (c.container and before == 0)
    )


def _reviews_no_fix(c: Cycle) -> bool:
    """Whether the review `c`, claimed from a fix, is its container's first round: counted at
    the claim though the fix it follows answered no rejection, so no review ran before it."""
    return c.review_counted and c.fix_for != Outcome.REJECT


def claim(c: Cycle) -> Cycle:
    action = next_action(c)
    if action is None:
        raise LifecycleError(f"a node at {c.status} has no step to claim")
    claimed = replace(c, status=_STEP_OF[action], claimed_from=c.status)
    if action == Action.INVESTIGATE:
        return replace(claimed, investigations=c.investigations + 1)
    if action == Action.FIX:
        return replace(claimed, fix_for=c.outcome)
    if action == Action.REVIEW and _counted(claimed, c.review_cycles):
        return replace(claimed, review_cycles=c.review_cycles + 1, review_counted=True)
    return claimed


def _progress(
    c: Cycle,
    status: Status,
    outcome: Outcome | None = None,
    merge_attempts: int | None = None,
) -> Cycle:
    return replace(
        c,
        status=status,
        claimed_from=None,
        review_counted=False,
        step_failures=0,
        resume_at=None,
        resync=False,
        outcome=c.outcome if outcome is None else outcome,
        merge_attempts=c.merge_attempts if merge_attempts is None else merge_attempts,
    )


def _fail(c: Cycle, resume: Status | None, caps: Caps) -> Cycle:
    """The one way a cycle becomes FAILED. `resume` is where the node stood had its cap not
    tripped; it is stored only while the node has an investigation left to spend."""
    owed = resume is not None and c.investigations < caps.investigations
    return replace(c, status=Status.FAILED, claimed_from=None, resume_at=resume if owed else None)


def _rejected(c: Cycle, caps: Caps) -> Cycle:
    rejected = _progress(c, Status.REVIEWED, Outcome.REJECT)
    # A review of a fix rejects to the owner, never into a second fix; and rejected code nobody
    # fixes, bound for the spec's target, has no parent review left to catch it, nor a step after
    # an investigation to fix it. A container's first review, though claimed from a fix, reviews
    # no fix, and neither does the review of a resolved sync: each rejects into its fix.
    if c.claimed_from == Status.FIXED and not (_reviews_no_fix(c) or c.resync):
        return _fail(rejected, Status.REVIEWED, caps)
    if c.onto_target and not c.fix:
        return _fail(rejected, None, caps)
    cap = caps.fix_rounds_container if c.container else caps.fix_rounds_task
    # Every other node spends at most one fix, so the fix-round caps bound only a sensitive one.
    out_of_rounds = c.sensitive and c.fix and c.review_cycles - 1 >= cap
    return _fail(rejected, Status.REVIEWED, caps) if out_of_rounds else rejected


def _landing_failed(c: Cycle, caps: Caps) -> Cycle:
    failed = not c.fix or c.merge_attempts >= caps.merge_attempts
    landing = _progress(c, Status.REVIEWED, Outcome.MERGE_FAILED, c.merge_attempts + 1)
    return _fail(landing, Status.REVIEWED, caps) if failed else landing


def _without_progress(c: Cycle, caps: Caps, back_to: Status, counts_as_failure: bool) -> Cycle:
    step_failures = c.step_failures + (1 if counts_as_failure else 0)
    stalled = replace(c, claimed_from=None, review_counted=False, step_failures=step_failures)
    if step_failures >= caps.step_failures:
        return _fail(stalled, back_to, caps)
    return replace(stalled, status=back_to)


def _back(c: Cycle, caps: Caps, counts_as_failure: bool) -> Cycle:
    if c.claimed_from is None:
        raise LifecycleError(
            f"{c.status} has no claimed_from to return to: re-import the node at the status its "
            "step was claimed from"
        )
    # A review that never delivered a verdict must not use up a fix round.
    uncounted = 1 if c.status == Status.REVIEWING and c.review_counted else 0
    returned = _without_progress(c, caps, c.claimed_from, counts_as_failure)
    return replace(returned, review_cycles=c.review_cycles - uncounted)


def advance(c: Cycle, event: Event, caps: Caps) -> Cycle:
    match (c.status, event):
        case (Status.INVESTIGATING, Event.COMPLETE):
            if c.resume_at is None:
                raise LifecycleError("INVESTIGATING with no resume_at: re-import the node")
            return _progress(c, c.resume_at, merge_attempts=0)
        case (Status.INVESTIGATING, Event.RELEASE | Event.EXPIRED | Event.RELEASE_BLOCKED):
            # The investigation stays spent: with no resume point the node is the owner's.
            return replace(c, status=Status.FAILED, claimed_from=None, resume_at=None)
        case (Status.IMPLEMENTING, Event.COMPLETE):
            return _progress(c, Status.IMPLEMENTED)
        case (Status.FIXING, Event.COMPLETE):
            return _progress(c, Status.FIXED)
        case (Status.REVIEWING, Event.APPROVE):
            read = replace(c, fix_disputed=False)
            return _progress(read, Status.REVIEWED, Outcome.APPROVE)
        case (Status.REVIEWING, Event.REJECT):
            return _rejected(replace(c, fix_disputed=False), caps)
        case (Status.MERGING, Event.MERGED):
            merged = replace(c, on_target=True)
            if not c.container and _minor_fix_owed(merged):
                return _progress(merged, Status.REVIEWED, Outcome.APPROVE)
            return _progress(merged, Status.DONE)
        case (Status.MERGING, Event.OWN_DEFECT):
            return _landing_failed(c, caps)
        case (status, Event.RELEASE | Event.EXPIRED) if status in IN_STEP:
            return _back(c, caps, counts_as_failure=True)
        case (status, Event.RELEASE_BLOCKED) if status in IN_STEP:
            return _back(c, caps, counts_as_failure=False)
        case (status, Event.RELEASE | Event.EXPIRED) if status in _UNCLAIMED_WITH_A_JOB:
            return _without_progress(c, caps, c.status, counts_as_failure=True)
        case (status, Event.RELEASE_BLOCKED) if status in _UNCLAIMED_WITH_A_JOB:
            return c
    raise LifecycleError(f"a node at {c.status} does not accept {event}")


def fix_round(c: Cycle) -> int:
    """The 1-based review round the fix `c` is in, or would start, answers; 0 for a fix
    answering a landing failure or an approve's minor findings, neither a review round."""
    answers = c.fix_for if c.status == Status.FIXING else c.outcome
    return c.review_cycles if answers == Outcome.REJECT else 0


def reopen(c: Cycle, children_all_completed: bool, new_branch: bool = False) -> Cycle:
    """A DONE container reopens to READY to take new children: its landed ones stay
    DONE, and it lands again once the new ones have."""
    completed_container = c.container and c.status == Status.DONE
    if c.status not in REOPENABLE and not completed_container:
        raise LifecycleError(
            "only FAILED, DEFERRED or ABANDONED reopen, and a DONE spec or plan; "
            f"this node is {c.status}"
        )
    # A fix owed on a rejection or a failed landing is still owed: starting over would land the
    # rejected code, unless the owner asked for a fresh branch. A node already landed on its
    # target reopens to land again, as before.
    owes_fix = c.fix and c.outcome in (Outcome.REJECT, Outcome.MERGE_FAILED)
    if c.status == Status.FAILED and owes_fix and not c.on_target and not new_branch:
        return Cycle(
            status=Status.REVIEWED,
            container=c.container,
            review=c.review,
            fix=c.fix,
            sensitive=c.sensitive,
            outcome=c.outcome,
            investigations=c.investigations,
        )
    ready = (
        Status.IMPLEMENTED
        if c.container and children_all_completed and not completed_container
        else Status.READY
    )
    return Cycle(
        status=ready,
        container=c.container,
        review=c.review,
        fix=c.fix,
        sensitive=c.sensitive,
        investigations=c.investigations,
    )


def _set_aside(c: Cycle, to: Status) -> Cycle:
    if c.status == Status.DONE:
        raise LifecycleError(f"a DONE node is landed code and cannot become {to}")
    if c.status == Status.SUPERSEDED:
        raise LifecycleError("this node is already SUPERSEDED; its replacement carries the work")
    if c.status in EXITS:
        raise LifecycleError(f"this node is already {c.status}; reopen it first")
    if c.status not in STABLE:
        raise LifecycleError(
            f"a node at {c.status} cannot become {to}: wait for its step to end, or stop it"
        )
    return replace(c, status=to, claimed_from=None, resume_at=None)


def defer(c: Cycle) -> Cycle:
    return _set_aside(c, Status.DEFERRED)


def abandon(c: Cycle) -> Cycle:
    return _set_aside(c, Status.ABANDONED)


def reset(c: Cycle, to: Status, outcome: Outcome | None) -> Cycle:
    if c.status in IN_STEP:
        raise LifecycleError(
            f"a node at {c.status} is in a step: wait for it to end, or stop it, then reset"
        )
    if c.status == Status.FAILED:
        raise LifecycleError(
            "a FAILED node leaves it through `tm task reopen`, which is the owner's: reset "
            "does not retry it"
        )
    if to not in _RESET_TARGETS:
        raise LifecycleError(f"reset goes to READY, IMPLEMENTED, REVIEWED, FIXED or DONE, not {to}")
    if to in (Status.IMPLEMENTED, Status.REVIEWED) and c.review_cycles > 0:
        raise LifecycleError(
            f"this node has been reviewed {c.review_cycles} time(s): a reset to {to} would buy "
            "another review without a count; reset it to READY, FIXED or DONE, or "
            "reopen it"
        )
    if to in (Status.REVIEWED, Status.FIXED) and outcome is None:
        raise LifecycleError(f"a reset to {to} needs --outcome")
    if to not in (Status.REVIEWED, Status.FIXED) and outcome is not None:
        raise LifecycleError(f"--outcome applies to a reset to REVIEWED or FIXED, not {to}")
    if to == Status.FIXED and outcome == Outcome.APPROVE:
        raise LifecycleError("a fix answers reject or merge_failed, never approve")
    if not c.fix and (to == Status.FIXED or outcome == Outcome.MERGE_FAILED):
        raise LifecycleError("this node has fix off: nothing fixes it; turn fix on first")
    return replace(
        c,
        status=to,
        claimed_from=None,
        step_failures=0,
        resume_at=None,
        resync=False,
        outcome=outcome,
        fix_for=outcome if to == Status.FIXED else None,
    )


def grant_investigation(c: Cycle, children_all_completed: bool) -> Cycle:
    """A FAILED cycle owing one investigate step whose completion resumes where a reopen
    would put the node."""
    if c.status != Status.FAILED:
        raise LifecycleError(f"only a FAILED node is investigated; this node is {c.status}")
    reopened = reopen(c, children_all_completed)
    return replace(reopened, status=Status.FAILED, claimed_from=None, resume_at=reopened.status)
