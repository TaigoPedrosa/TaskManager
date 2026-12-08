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
    model_config = ConfigDict(extra="forbid")

    file_path: str
    task_id: str
    lock_type: LockType = LockType.WRITE
