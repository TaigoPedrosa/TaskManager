import re
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from taskmanager.core.enums import CONTAINERS, NodeKind, RelationType
from taskmanager.core.status import (
    BEFORE_LANDING,
    IN_STEP,
    ON_TARGET,
    ConditionStage,
    DecisionStatus,
    Merge,
    Outcome,
    Status,
)

# An approve's fix answers the minor findings it left open: a task's after its merge, a
# container's before it.
_FIX_ANSWERS = frozenset({Outcome.REJECT, Outcome.MERGE_FAILED, Outcome.APPROVE})


# The stable statuses a failed node can be investigated back to, as `nodes.resume_at` accepts.
_RESUMABLE = frozenset({Status.READY, Status.IMPLEMENTED, Status.REVIEWED, Status.FIXED})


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
    # The review it is in counted as a round when claimed, which a verdict or a give-back reads.
    review_counted: bool = False
    merge_attempts: int = Field(default=0, ge=0)
    step_failures: int = Field(default=0, ge=0)
    # Its code reached its landing target and nothing has moved it back before landing since.
    on_target: bool = False
    # Investigations claimed on it, for its life; `max_investigations` caps them.
    investigations: int = Field(default=0, ge=0)
    # Where a failed node goes once its investigation completes.
    resume_at: Status | None = None
    # Its last fix closed with a blocking finding disputed, which the next verdict reads.
    fix_disputed: bool = False
    # Repository to the merge commit of each sync an agent resolved on its branch after its
    # approve: the next review reads those commits alone.
    resync: dict[str, list[str]] = Field(default_factory=dict)
    branch: str | None = None
    requires: list[str] = Field(default_factory=list)
    merge_order: list[str] = Field(default_factory=list)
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
        # A merge, and a rollup with nothing to merge, write DONE; a move back before merging
        # (a rollup over a child back in play, a reopen, a reset) writes READY or IMPLEMENTED.
        # Every status between keeps what the node held.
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
    # Which of the source's steps a `depends_on` edge holds: `landing` only its own merge step.
    stage: ConditionStage = ConditionStage.CLAIM
