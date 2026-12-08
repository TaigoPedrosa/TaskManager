"""Which node the graph would claim next, and which of those fit one wave: pure functions of a
`Snapshot`, so `Claims`, `tm wave discover` and the wave simulator choose exactly alike.

A live condition needs a command run, which a snapshot alone cannot do, so `blocked_reason` here
never runs one; `Claims.blocked_reason` layers that live check on top, over the same snapshot. A
caller with no live check available (the wave simulator, run ahead of any real claim) may pass
`cached_conditions`, the same condition-result cache `DisplayView` reads once per view, instead.
"""

from taskmanager.engine.selection.candidates import _ancestor_spec, _in_scope, candidates, next_step
from taskmanager.engine.selection.holds_after import (
    blocked_reason,
    blocked_reason_after_condition,
    gated_repos,
    ordered_repos,
    repos_of,
    ungated_reason,
)
from taskmanager.engine.selection.holds_before import blocked_reason_before_condition
from taskmanager.engine.selection.select import free_width, select

__all__ = [
    "_ancestor_spec",
    "_in_scope",
    "blocked_reason",
    "blocked_reason_after_condition",
    "blocked_reason_before_condition",
    "candidates",
    "free_width",
    "gated_repos",
    "next_step",
    "ordered_repos",
    "repos_of",
    "select",
    "ungated_reason",
]
