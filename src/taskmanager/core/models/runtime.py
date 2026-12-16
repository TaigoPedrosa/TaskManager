import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from taskmanager.core.enums import LockType
from taskmanager.core.status import Action, JobKind, JobState

# `blocked` exits `tm task start` with nothing written: a lease never holds it.
LeaseAction = Literal[
    Action.IMPLEMENT, Action.REVIEW, Action.FIX, Action.MERGE, Action.SYNC, Action.INVESTIGATE
]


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
    # What an investigate claim read of its node; the close compares it to show a change.
    investigate_hash: str | None = None
    # When the claim finished: every worktree it cuts is cut and its result is computed. Null
    # while the claim still runs, which `worktree_path` cannot say for a claim that sets none.
    claim_ready_at: datetime | None = None


class PhasePart(BaseModel):
    """One timed piece of a phase: a verification run, a gate run or rerun, a lock wait, a push or the
    after-merge hook."""

    model_config = ConfigDict(extra="forbid")

    name: Literal[
        "verify", "gate_tip", "gate_base", "gate_rerun", "lock_wait", "push", "after_merge"
    ]
    started_at: datetime
    # Wall seconds to 0.1, None while the part runs.
    seconds: float | None = None
    ok: bool | None = None
    timed_out: bool = False
    # How a base gate run was had: run by this job, read from the cache, or waited for.
    served: Literal["ran", "cached", "waited"] | None = None
    lock: Literal["branch", "push"] | None = None


class JobPhase(BaseModel):
    """One run of a step: `step` is the runner's step-table key. `outcome` is the next step's
    key, the state the step ended the job in, or `expired`."""

    model_config = ConfigDict(extra="forbid")

    step: str
    started_at: datetime
    ended_at: datetime | None = None
    outcome: str | None = None
    parts: list[PhasePart] = Field(default_factory=list)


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
    started_at: datetime | None = None
    ended_at: datetime | None = None
    phases: list[JobPhase] = Field(default_factory=list)

    def active_seconds(self, now: datetime) -> float | None:
        """Time spent inside a step. An open phase counts to `now` while the job runs."""
        if not self.phases:
            return None
        total = 0.0
        for phase in self.phases:
            end = phase.ended_at
            if end is None and self.state == JobState.RUNNING:
                end = now
            if end is not None:
                total += (end - phase.started_at).total_seconds()
        return total

    def parked_seconds(self, now: datetime) -> float | None:
        """Time between a phase that stopped for an agent and the next phase, the job's end, or
        `now` while the job stays parked."""
        if not self.phases:
            return None
        total = 0.0
        for i, phase in enumerate(self.phases):
            if phase.outcome != JobState.NEEDS_AGENT or phase.ended_at is None:
                continue
            if i + 1 < len(self.phases):
                resumed: datetime | None = self.phases[i + 1].started_at
            else:
                resumed = self.ended_at or (now if self.state == JobState.NEEDS_AGENT else None)
            if resumed is not None:
                total += (resumed - phase.ended_at).total_seconds()
        return total

    def gate_seconds(self) -> float | None:
        return self._part_seconds({"gate_tip", "gate_base", "gate_rerun"})

    def lock_seconds(self) -> float | None:
        return self._part_seconds({"lock_wait"})

    def _part_seconds(self, names: set[str]) -> float | None:
        parts = [p for phase in self.phases for p in phase.parts if p.name in names]
        return sum(p.seconds or 0.0 for p in parts) if parts else None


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
    # Why a run that finished, red or green, ran no test; set exactly when `tests_ran` is 0.
    no_tests: str | None = None
    # Wall seconds, whether the run was killed at its timeout, and the junit testcases that ran;
    # the baseline cache stores none of them.
    seconds: float = 0.0
    timed_out: bool = False
    cases: tuple[GateCase, ...] = ()
    # The tests a finished run ran, as its report or its `tests_ran` pattern counts them; None
    # when it did not finish, or its gate declares neither, so nothing counts them.
    tests_ran: int | None = None


class FileLock(BaseModel):
    """One lock row: `file_path` is `<repo>:<path>` and `scope` the `::<symbol>` or `#<heading>`
    text after it, empty for the whole file. `domain` is the branch the holder's edits land on,
    as `lock_domain` names it; rows of two domains never hold each other."""

    model_config = ConfigDict(extra="forbid")

    domain: str
    file_path: str
    scope: str = ""
    task_id: str
    lock_type: LockType = LockType.EXCLUSIVE

    @property
    def key(self) -> str:
        return self.file_path + self.scope
