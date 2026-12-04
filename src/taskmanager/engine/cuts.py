"""The reason a tm cut locks its worktree with, which says who made the cut and so whether
anything still owns it."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal

from taskmanager.db.utils import job_process_alive

PREFIX = "tm cut "


@dataclass(frozen=True)
class CutOwner:
    kind: Literal["lease", "job"]
    id: str


def cut_reason(owner: CutOwner) -> str:
    return f"{PREFIX}{owner.kind} {owner.id}"


def parse_cut_reason(reason: str) -> CutOwner | None:
    """None for every reason tm did not write: `initializing` and a hand lock included."""
    if not reason.startswith(PREFIX):
        return None
    parts = reason[len(PREFIX) :].split(" ")
    if len(parts) != 2 or parts[0] not in ("lease", "job") or not parts[1]:
        return None
    kind: Literal["lease", "job"] = "lease" if parts[0] == "lease" else "job"
    return CutOwner(kind, parts[1])


def cut_alive(owner: CutOwner, tokens: Collection[str], running: Mapping[str, int | None]) -> bool:
    """`tokens` holds every lease row's token and `running` each RUNNING job's pid by id. A job
    whose process cannot be asked about counts as alive: a cut kept wrongly is found by the next
    drop, a cut dropped wrongly loses a running landing's tree."""
    if owner.kind == "lease":
        return owner.id in tokens
    if owner.id not in running:
        return False
    pid = running[owner.id]
    if pid is None:
        return True
    try:
        return job_process_alive(owner.id, pid)
    except OSError:
        return True
