import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from taskmanager.core.enums import (
    CONTAINERS,
    LedgerCommand,
    LockType,
    NodeKind,
    RelationType,
    VerificationType,
)
from taskmanager.core.status import (
    BEFORE_LANDING,
    IN_STEP,
    ON_TARGET,
    Action,
    CheckResult,
    ConditionStage,
    DecisionStatus,
    FindingSource,
    FindingState,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Severity,
    Status,
)

# An approve's fix answers the minor findings it left open, after the node landed.
_FIX_ANSWERS = frozenset({Outcome.REJECT, Outcome.MERGE_FAILED, Outcome.APPROVE})

# `blocked` exits `tm task start` with nothing written: a lease never holds it.
LeaseAction = Literal[
    Action.IMPLEMENT, Action.REVIEW, Action.FIX, Action.MERGE, Action.SYNC, Action.INVESTIGATE
]
# The stable statuses a failed node can be investigated back to, as `nodes.resume_at` accepts.
_RESUMABLE = frozenset(
    {Status.READY, Status.IMPLEMENTED, Status.REVIEWED, Status.FIXED, Status.LANDED}
)


class Node(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: NodeKind
    title: str
    status: Status | DecisionStatus = Status.READY
    priority: int = Field(default=50, ge=1, le=100)
    ordinal: int = 0
    target_repo: str | None = None
    acceptable_models: list[str] = Field(default_factory=list)
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    claimed_from: Status | None = None
    review: bool = True
    fix: bool = True
    merge: Merge = Merge.SPEC
    outcome: Outcome | None = None
    verdict: str | None = None
    fix_for: Outcome | None = None
    review_cycles: int = Field(default=0, ge=0)
    merge_attempts: int = Field(default=0, ge=0)
    step_failures: int = Field(default=0, ge=0)
    # Its code reached its landing target and nothing has moved it back before landing since.
    on_target: bool = False
    # Investigations claimed on it, for its life; `max_investigations` caps them.
    investigations: int = Field(default=0, ge=0)
    # Where a failed node goes once its investigation completes.
    resume_at: Status | None = None
    branch: str | None = None
    requires: list[str] = Field(default_factory=list)
    land_order: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @model_validator(mode="before")
    @classmethod
    def _review_defaults_by_kind(cls, data: Any) -> Any:
        # A task and a spec review and fix unless their planner opts out; a plan reviews only
        # when its planner asks, and a decision never does.
        if isinstance(data, dict):
            on = data.get("kind", NodeKind.TASK) in (NodeKind.TASK, NodeKind.SPEC)
            return {"review": on, "fix": on, **data}
        return data

    @model_validator(mode="after")
    def _status_fits_kind(self) -> Self:
        is_decision = self.kind == NodeKind.DECISION
        if is_decision and "status" not in self.model_fields_set:
            self.status = DecisionStatus.OPEN
        if isinstance(self.status, DecisionStatus) != is_decision:
            raise ValueError(f"a {self.kind.value} cannot hold status {self.status.value}")
        return self

    @model_validator(mode="after")
    def _cycle_is_readable(self) -> Self:
        # Every reader runs the pure lifecycle over these fields; a shape it cannot read would
        # stop every sweep, discovery and claim in the estate, so no writer may store one.
        in_step = self.status in IN_STEP
        if in_step and self.claimed_from is None:
            raise ValueError(
                f"{self.id}: {self.status.value} has no claimed_from; a step is entered only by "
                "a claim, which records the status it was claimed from"
            )
        if not in_step and self.claimed_from is not None:
            raise ValueError(
                f"{self.id}: claimed_from is set on {self.status.value}, which is in no step"
            )
        if (self.status == Status.INVESTIGATING) != (self.claimed_from == Status.FAILED):
            raise ValueError(
                f"{self.id}: {self.status.value} is claimed from {self.claimed_from}; only "
                "an investigation is claimed from FAILED, and always from it"
            )
        if self.status == Status.REVIEWED and self.outcome is None:
            raise ValueError(
                f"{self.id}: REVIEWED needs an outcome: approve, reject or merge_failed"
            )
        if self.status == Status.FIXED and self.fix_for not in _FIX_ANSWERS:
            raise ValueError(f"{self.id}: FIXED needs fix_for approve, reject or merge_failed")
        if self.resume_at is not None and self.resume_at not in _RESUMABLE:
            raise ValueError(
                f"{self.id}: resume_at {self.resume_at.value} is not a status a step ends on"
            )
        # Only a failed node, or one under investigation, resumes: every other write drops it
        # here, so no writer that moves a node off FAILED has to remember to.
        if self.status not in (Status.FAILED, Status.INVESTIGATING):
            self.resume_at = None
        return self

    @model_validator(mode="after")
    def _on_target_follows_landing(self) -> Self:
        # A landing, and a rollup with nothing to land, write LANDED or COMPLETED; a move back
        # before landing (a rollup over a child back in play, a reopen, a reset) writes READY or
        # IMPLEMENTED. Every status between keeps what the node held.
        if self.status in ON_TARGET:
            self.on_target = True
        elif self.status in BEFORE_LANDING:
            self.on_target = False
        return self

    def checked(self) -> Node:
        """This node re-validated: `model_copy` skips the validators, so a writer calls this
        before it stores a copy."""
        return Node.model_validate(self.model_dump())


def backup_of(node: Node, merge: str) -> str | None:
    """The branch that holds the granular history of a landed container's first landing, read
    from its `:merge` section: the branch `tm task reopen --new-branch` set aside (`retired:`, which
    nothing else writes), else the container's own (`backup:`), which a fix continues. None when
    no child landed on that branch, since the landing writes no `backup:` line then."""
    if node.kind not in CONTAINERS or not node.on_target:
        return None
    kept = re.findall(r"^(backup|retired): (\S+)$", merge, re.MULTILINE)
    names = {key: name for key, name in reversed(kept)}
    return names.get("retired") or names.get("backup") if "backup" in names else None


class Condition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    idx: int = 0
    needs: str
    command: str
    stage: ConditionStage = ConditionStage.CLAIM


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    number: int = 0
    source: FindingSource = FindingSource.REVIEW
    severity: Severity
    at: str = Field(pattern=r"\S")
    breaks: str = Field(pattern=r"\S")
    rule: str | None = None
    state: FindingState = FindingState.OPEN
    # The commit that closed it, or the evidence that disputes it.
    answer: str | None = None


class Check(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    number: int = 0
    deleted: str = Field(pattern=r"\S")
    result: CheckResult
    # The test that failed, for a red check; why no test can, for a waived one.
    test: str | None = None

    @model_validator(mode="after")
    def _red_names_its_test(self) -> Self:
        if (self.result == CheckResult.GREEN) == bool(self.test and self.test.strip()):
            raise ValueError(
                "a red check names the test that failed and a waived one why; a green one "
                "names none"
            )
        return self


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    number: int = 0
    text: str = Field(pattern=r"\S")


class NodeSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    section_key: str
    ordinal: int
    header: str
    content: str


class NodeRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    target_id: str
    relation_type: RelationType
    metadata: dict[str, Any] = Field(default_factory=dict)


class NodeVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    node_id: str
    verification_type: VerificationType
    target_path: str
    expected_pattern: str | None = None
    codegraph_query_json: str | None = None


class Lease(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    agent_id: str
    session_id: str
    account_id: str | None = None
    worktree_path: str | None = None
    branch_name: str
    acquired_at: datetime = Field(default_factory=datetime.now)
    last_heartbeat: datetime = Field(default_factory=datetime.now)
    ttl_seconds: int | None = 300
    action: LeaseAction | None = None
    review_hash: str | None = None
    # The tier or pinned id tm routed the step to, stored in the `model` column.
    route: str | None = None
    # Names one claim, not an agent: a dispatcher reuses agent names, so only this tells a
    # step's closer from an earlier claim of the same node under the same name.
    token: str = Field(default_factory=lambda: uuid.uuid4().hex)


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    kind: JobKind
    node_id: str
    repo: str
    target: str
    state: JobState = JobState.RUNNING
    step: str | None = None
    worktree: str | None = None
    pid: int | None = None
    heartbeat: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))
    result: dict[str, Any] = Field(default_factory=dict)


class BranchLock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    branch: str
    holder: str
    heartbeat: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))


@dataclass(frozen=True)
class GateCase:
    """One junit testcase a gate run reported: its id in the failing-id form, the name it was
    reported under, its own seconds, and whether it failed."""

    id: str
    name: str
    seconds: float
    failed: bool


@dataclass(frozen=True)
class GateRun:
    exit_code: int
    failing: frozenset[str] | None
    tail: str
    # Why a run that exited 0 still ran no tests; the baseline cache does not store it.
    no_tests: str | None = None
    # Wall seconds, whether the run was killed at its timeout, and its junit testcases; the
    # baseline cache stores none of them.
    seconds: float = 0.0
    timed_out: bool = False
    cases: tuple[GateCase, ...] = ()


class FileLock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_path: str
    task_id: str
    lock_type: LockType = LockType.WRITE


class LedgerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    timestamp: datetime = Field(default_factory=datetime.now)
    actor_id: str
    command: LedgerCommand | str
    target_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    diff: dict[str, Any] = Field(default_factory=dict)
