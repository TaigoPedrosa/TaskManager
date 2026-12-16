from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Self

from taskmanager.core.enums import CONTAINERS
from taskmanager.core.lockscope import LockKey, lock_domain
from taskmanager.core.models import Node
from taskmanager.core.status import Action, ConditionStage
from taskmanager.db.cache_repo import _command_hash
from taskmanager.db.node_repo import node_keys
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.selection.holds_before import blocked_reason_before_condition
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    closes_knot,
    cycle_text,
    file_holders,
    released_waits,
)
from taskmanager.engine.stepgraph import Snapshot


def ordered_repos(
    found: set[str], merge_order: Sequence[str], repo_order: Sequence[str]
) -> list[str]:
    """`found`, `merge_order` first, then `repo_order`, then by name -- the one ordering
    `Operations.repos_of` (a single live node) and `repos_of` below (a whole snapshot) both sort
    by, so a container's repository order never depends on which of the two read it."""
    order = [*merge_order, *repo_order]
    return sorted(found, key=lambda r: (order.index(r) if r in order else len(order), r))


def repos_of(snap: Snapshot, node_id: str, repo_order: Sequence[str] = ()) -> list[str]:
    """A task's target repository; a container's, the repositories of its counted descendants in
    landing order (`merge_order`, then `repo_order`, then by name)."""
    data = snap.graph_data()
    node = data.nodes.get(node_id)
    if node is None:
        return []
    if node.kind not in CONTAINERS:
        return [node.target_repo] if node.target_repo else []
    found = {
        child.target_repo
        for d in snap.counted_descendants(node_id)
        if (child := data.nodes.get(d)) is not None and child.target_repo
    }
    return ordered_repos(found, node.merge_order, repo_order)


def _locked_files(node_id: str, action: Action | None, snap: Snapshot) -> list[LockKey]:
    """The keys a claim of `node_id` locks, through the one lock-set implementation
    (`SnapshotBuilder.lock_set`) `Claims` itself locks through -- so the set a claim takes and the
    set discovery checks can never drift apart."""
    if action not in (Action.IMPLEMENT, Action.FIX):
        return []
    return SnapshotBuilder.lock_set(node_id, snap)


def unproved_reason(node: Node, snap: Snapshot) -> str | None:
    """Why `node`'s work cannot start yet: it has no check, locks no file, or a row of it was never
    seen red where its work is absent, so its passing later would prove nothing."""
    data = snap.graph_data()
    rows = data.verifications.get(node.id, [])
    if not rows:
        return "no verifications"
    if not node_keys(node, rows):
        return "no declared_files"
    unproved = [v.target_path for v in rows if (node.id, v.row_key) not in data.proved]
    if not unproved:
        return None
    return f"unproved: {', '.join(unproved)} never seen red (tm verify run {node.id})"


def blocked_reason_after_condition(
    node: Node, snap: Snapshot, action: Action | None, *, repo_order: Sequence[str] = ()
) -> str | None:
    """The claimability checks that come after a condition's command has run: whether there is a
    next action at all, then target_repo and file-lock conflicts. None when none of these blocks
    `node`."""
    if action is None:
        return f"{node.status} has no next action"
    held_row = snap.nodes[node.id].row_break if node.id in snap.nodes else None
    if held_row is not None:
        return held_row
    if action == Action.IMPLEMENT and not node.target_repo:
        return "no target_repo: a task is cut and landed in its target repository"
    if action == Action.IMPLEMENT and (unproved := unproved_reason(node, snap)) is not None:
        return unproved
    if action == Action.MERGE and not repos_of(snap, node.id, repo_order):
        return "nothing to land: no task under it names a target_repo"
    keys = _locked_files(node.id, action, snap)
    held = SnapshotBuilder.conflicts(keys, lock_domain(snap, node.id, action), snap) if keys else {}
    if held:
        return "declared files locked: " + ", ".join(
            f"{k.key} ({k.mode}, {held[str(k.key)].task_id})"
            for k in sorted(keys, key=lambda k: str(k.key))
            if str(k.key) in held
        )
    freed = released_waits(snap).get(node.id)
    holders = [h for h in file_holders(snap, node) if freed is None or h != freed.holder]
    if holders:
        return f"declared files wait on {', '.join(holders)} to land"
    if action == Action.IMPLEMENT and (closing := closes_knot(snap, node)) is not None:
        return f"starting it closes a wait cycle: {cycle_text(closing[1])}"
    return None


def _condition_reason_cached(
    node: Node,
    snap: Snapshot,
    action: Action | None,
    cached_conditions: Mapping[tuple[str, int], tuple[str, int]],
) -> str | None:
    """The same condition check `Claims._condition_reason` runs live, read instead from a
    condition-result cache taken once for the whole call (`DisplayView`'s own `_unmet`): a
    simulated wave has no real claim to run a command under, so a stale cached result -- or none
    at all, which reads as met -- is the only signal it can ever have."""
    data = snap.graph_data()
    stages = {ConditionStage.CLAIM}
    if action == Action.MERGE:
        stages.add(ConditionStage.MERGE)
    for condition in data.conditions.get(node.id, []):
        if condition.stage not in stages:
            continue
        entry = cached_conditions.get((node.id, condition.idx))
        if entry is None:
            continue
        command_hash, exit_code = entry
        if command_hash == _command_hash(condition.command) and exit_code != 0:
            return f"condition unmet: {condition.needs}"
    return None


def blocked_reason(
    node: Node,
    snap: Snapshot,
    action: Action | None,
    *,
    repo_order: Sequence[str] = (),
    cached_conditions: Mapping[tuple[str, int], tuple[str, int]] | None = None,
) -> str | None:
    """Why `node` cannot be claimed now, the first reason in claimability order, everything but a
    live condition check; None when nothing here blocks it. `cached_conditions`, when given, folds
    in the same cached condition result a display reads, ahead of "no next action" exactly where a
    live claim's own condition check runs."""
    reason = blocked_reason_before_condition(node, snap, action)
    if reason is not None:
        return reason
    if cached_conditions is not None:
        reason = _condition_reason_cached(node, snap, action, cached_conditions)
        if reason is not None:
            return reason
    return blocked_reason_after_condition(node, snap, action, repo_order=repo_order)


class Gated(frozenset[str]):
    """The repositories whose main gate names its failures; `bare` holds each whose main gate
    declares neither junit nor failing_pattern, which counts as no gate."""

    bare: frozenset[str]

    def __new__(cls, gated: Iterable[str] = (), bare: Iterable[str] = ()) -> Self:
        made = super().__new__(cls, gated)
        made.bare = frozenset(bare)
        return made


def gated_repos(config: ProjectConfig) -> Gated:
    mains = {
        repo: found.gates["main"] for repo, found in config.repos.items() if "main" in found.gates
    }
    return Gated(
        (repo for repo, gate in mains.items() if gate.names_failures()),
        (repo for repo, gate in mains.items() if not gate.names_failures()),
    )


def ungated_reason(repos: Sequence[str], gated: Collection[str]) -> str | None:
    """Why a node landing in `repos` is held when only `gated` have a main gate that names its
    failures: its chain could only stop at its landing."""
    repo = next((r for r in repos if r not in gated), None)
    if repo is None:
        return None
    if isinstance(gated, Gated) and repo in gated.bare:
        return (
            f"repos.{repo}.gates.main declares neither junit nor failing_pattern, so nothing "
            f"lands in {repo}; set one with `tm config set repos.{repo}.gates.main.failing_pattern "
            '"<a pattern whose one group captures a failing test\'s id>"`'
        )
    return (
        f"repos.{repo}.gates.main is not configured, so nothing lands in {repo}; set it with "
        f'`tm config set repos.{repo}.gates.main.command "<your test command>"`'
    )
