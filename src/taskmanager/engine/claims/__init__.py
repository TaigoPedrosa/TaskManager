"""The claims engine: the only writer of a node's position in the dispatch cycle.

Every verb reads the stored cycle, asks the pure lifecycle rules for the next one, and writes it
with its lease change and the parents' rollup in one state.db transaction.
"""

from taskmanager.engine.claims.close import ClaimsClose
from taskmanager.engine.claims.core import (
    LIVE_JOBS,
    Blocker,
    DecisionSpec,
    SyncPair,
    UnknownHarness,
    require_harness,
)
from taskmanager.engine.claims.findings import ClaimsFindings
from taskmanager.engine.claims.repair import ClaimsRepair
from taskmanager.engine.claims.start import ClaimsStart
from taskmanager.engine.claims.sweep import ClaimsSweep
from taskmanager.engine.claims.sync import ClaimsSync
from taskmanager.engine.claims.verify import ClaimsVerify
from taskmanager.engine.claims.worktrees import ClaimsWorktrees, squash_lines


class Claims(
    ClaimsStart,
    ClaimsClose,
    ClaimsRepair,
    ClaimsWorktrees,
    ClaimsSweep,
    ClaimsSync,
    ClaimsFindings,
    ClaimsVerify,
):
    pass


__all__ = [
    "LIVE_JOBS",
    "Blocker",
    "Claims",
    "DecisionSpec",
    "SyncPair",
    "UnknownHarness",
    "require_harness",
    "squash_lines",
]
