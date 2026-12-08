from enum import StrEnum


class Status(StrEnum):
    READY = "READY"
    IMPLEMENTING = "IMPLEMENTING"
    IMPLEMENTED = "IMPLEMENTED"
    REVIEWING = "REVIEWING"
    REVIEWED = "REVIEWED"
    FIXING = "FIXING"
    FIXED = "FIXED"
    MERGING = "MERGING"
    INVESTIGATING = "INVESTIGATING"
    LANDED = "LANDED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    DEFERRED = "DEFERRED"
    ABANDONED = "ABANDONED"
    SUPERSEDED = "SUPERSEDED"


IN_STEP: frozenset[Status] = frozenset(
    {Status.IMPLEMENTING, Status.REVIEWING, Status.FIXING, Status.MERGING, Status.INVESTIGATING}
)
EXITS: frozenset[Status] = frozenset({Status.DEFERRED, Status.ABANDONED, Status.SUPERSEDED})
STABLE: frozenset[Status] = frozenset(
    {
        Status.READY,
        Status.IMPLEMENTED,
        Status.REVIEWED,
        Status.FIXED,
        Status.LANDED,
        Status.COMPLETED,
        Status.FAILED,
    }
)
# A set-aside child can never complete, so a container's rollup counts it on neither side.
SET_ASIDE = EXITS
# Code on its landing target: completed, or landed with its one review still owed.
ON_TARGET: frozenset[Status] = frozenset({Status.LANDED, Status.COMPLETED})
# Held only before a node's code lands. A container lands before its review, so the review and
# fix statuses can come either side of its landing.
BEFORE_LANDING: frozenset[Status] = frozenset(
    {Status.READY, Status.IMPLEMENTING, Status.IMPLEMENTED}
)


class DecisionStatus(StrEnum):
    OPEN = "OPEN"
    ANSWERED = "ANSWERED"
    WITHDRAWN = "WITHDRAWN"


class Outcome(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    MERGE_FAILED = "merge_failed"


class Merge(StrEnum):
    PARENT = "parent"
    SPEC = "spec"


class Phase(StrEnum):
    QUEUED = "QUEUED"
    DISPATCHED = "DISPATCHED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    DEFERRED = "DEFERRED"
    ABANDONED = "ABANDONED"
    SUPERSEDED = "SUPERSEDED"


class DisplayStatus(StrEnum):
    READY = "READY"
    IMPLEMENTING = "IMPLEMENTING"
    REVIEWING = "REVIEWING"
    FIXING = "FIXING"
    MERGING = "MERGING"
    INVESTIGATING = "INVESTIGATING"
    COMPLETED = "COMPLETED"
    LANDED = "LANDED"
    FAILED = "FAILED"
    DEFERRED = "DEFERRED"
    ABANDONED = "ABANDONED"
    SUPERSEDED = "SUPERSEDED"
    WAITING_REVIEW = "WAITING_REVIEW"
    WAITING_FIX = "WAITING_FIX"
    WAITING_MERGE = "WAITING_MERGE"
    WAITING_MERGE_AGENT = "WAITING_MERGE_AGENT"
    WAITING_INVESTIGATE = "WAITING_INVESTIGATE"
    STALE = "STALE"
    AWAITING_DECISION = "AWAITING_DECISION"
    BLOCKED_BY_TASK = "BLOCKED_BY_TASK"
    BLOCKED_BY_CONDITION = "BLOCKED_BY_CONDITION"
    BLOCKED_BY_SYNC = "BLOCKED_BY_SYNC"
    BLOCKED_BY_LEASE = "BLOCKED_BY_LEASE"


class Action(StrEnum):
    IMPLEMENT = "implement"
    REVIEW = "review"
    FIX = "fix"
    MERGE = "merge"
    SYNC = "sync"
    INVESTIGATE = "investigate"
    BLOCKED = "blocked"


class Event(StrEnum):
    COMPLETE = "complete"
    APPROVE = "approve"
    REJECT = "reject"
    LANDED = "landed"
    OWN_DEFECT = "own_defect"
    RELEASE = "release"
    RELEASE_BLOCKED = "release_blocked"
    EXPIRED = "expired"


class JobKind(StrEnum):
    LAND = "land"
    SYNC = "sync"
    # A command a step runs detached under its own lease: tm's process, never a step of its own.
    COMMAND = "command"


class JobState(StrEnum):
    RUNNING = "running"
    NEEDS_AGENT = "needs_agent"
    SUCCEEDED = "succeeded"
    OWN_DEFECT = "own_defect"
    CONDITION_UNMET = "condition_unmet"
    # The job's lease was swept or released before the job finished: a killed job must not
    # read as running forever and hold its node.
    EXPIRED = "expired"
    # A command job whose command exited non-zero, or whose runner stopped before it did.
    FAILED = "failed"


class ConditionStage(StrEnum):
    CLAIM = "claim"
    LANDING = "landing"


class DecisionEffect(StrEnum):
    NONE = "none"
    ABANDON = "abandon"
    DEFER = "defer"
    REOPEN = "reopen"
    DROP_EDGE = "drop_edge"


class Severity(StrEnum):
    # A blocking finding holds the landing; a minor one is fixed after it.
    BLOCKING = "blocking"
    MINOR = "minor"


class FindingSource(StrEnum):
    REVIEW = "review"
    LANDING = "landing"


class FindingState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    DISPUTED = "disputed"


class Ruling(StrEnum):
    # The owner's answer to a disagreement over a finding, which binds every later review.
    UPHELD = "upheld"
    DISMISSED = "dismissed"
    MINOR = "minor"
