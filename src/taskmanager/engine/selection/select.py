from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from taskmanager.core.lockscope import conflicts, lock_domain
from taskmanager.core.status import Action
from taskmanager.engine.selection.candidates import Candidate, _reserved
from taskmanager.engine.selection.holds_after import _locked_files
from taskmanager.engine.snapshot import closes_knot, cycle_text, release_text, released_waits
from taskmanager.engine.stepgraph import Snapshot, migration_holders


@dataclass(frozen=True)
class Selection:
    chosen: list[dict[str, object]]
    held: list[str] = field(default_factory=list)
    waiting_for_slot: int = 0


def tier_of(route: str | None, strong: Collection[str]) -> str:
    """The tier a route counts against: a `strong` id is strong, `light` is light, and every other
    ref, a pinned model id included, is standard."""
    if route in strong:
        return "strong"
    return "light" if route == "light" else "standard"


def tier_caps(
    slots: int, max_strong: int, max_standard: int | None = None, max_light: int | None = None
) -> dict[str, int]:
    """The caps below `slots` that bind a wave: strong always, standard and light only when set
    under the width, since a cap at or above it never holds a step the width does not."""
    caps = {"strong": max_strong}
    for tier, cap in (("standard", max_standard), ("light", max_light)):
        if cap is not None and cap < slots:
            caps[tier] = cap
    return caps


def free_width(
    slots: int,
    caps: Mapping[str, int],
    held: Sequence[str | None],
    pending: Sequence[str | None],
    strong: Collection[str],
) -> tuple[int, dict[str, int]]:
    """The slots and each tier's slots left of the estate's width once `held` (the route of each
    lease with a TTL) and `pending` (the model of each reserved node no lease holds yet) are
    counted. Unfloored: `select` reads a count at or below 0 as full."""
    taken = Counter(tier_of(route, strong) for route in (*held, *pending))
    return slots - len(held) - len(pending), {tier: caps[tier] - taken[tier] for tier in caps}


def select(
    candidates: list[Candidate],
    snap: Snapshot,
    size: int,
    tier_free: Mapping[str, int],
    exclude: Sequence[str] = (),
    hold_merge: Sequence[str] = (),
    *,
    reserved: Sequence[str] = (),
    strong: Collection[str],
) -> Selection:
    """The wave `candidates` fills `size` slots with, at most `tier_free[tier]` of them on each
    tier, skipping `exclude` and holding `hold_merge`'s merges back. A `reserved` id (a live reservation)
    and an `exclude` id that could be claimed now both hold their declared files; an `exclude` id
    held on a dependency, a decision or a lock will not run this wave and holds none."""
    excluded = set(exclude)
    merge_held = set(hold_merge)
    held: list[str] = []
    chosen: list[dict[str, object]] = []
    taken = _reserved(exclude, snap, only_claimable=True)
    for key, owner in _reserved(reserved, snap).items():
        taken[key] = owner
    # Whoever this wave starts, or another run is about to, counts as started for the check.
    starting = list(dict.fromkeys(taken.values()))
    chain_holders: dict[str, dict[str, str]] = {}
    free = dict(tier_free)
    waiting = 0
    for cand in candidates:
        node = cand.node
        if node.id in excluded:
            held.append(f"{node.id}: excluded by args")
            continue
        if cand.action == Action.MERGE and node.id in merge_held:
            held.append(f"{node.id}: merge held by the dispatcher")
            continue
        repo = node.target_repo or ""
        migration = snap.nodes[node.id].writes_migration
        files = _locked_files(node.id, cand.action, snap)
        domain = lock_domain(snap, node.id, cand.action) if files else ""
        why: list[str] = []
        if cand.action == Action.IMPLEMENT and migration:
            if repo not in chain_holders:
                chain_holders[repo] = migration_holders(snap, repo)
            holder = chain_holders[repo].get(node.id)
            if holder is not None:
                why.append(f"{repo} migration chain held by {holder}")
        overlapping = list(
            dict.fromkeys(
                owner
                for key in files
                for (held_domain, theirs), owner in taken.items()
                if held_domain == domain and conflicts(key, theirs)
            )
        )
        if overlapping:
            why.append(f"declared_files overlap {', '.join(overlapping)}")
        if cand.action == Action.IMPLEMENT and starting:
            closing = closes_knot(snap, node, starting)
            if closing is not None:
                why.append(f"starting it closes a wait cycle: {cycle_text(closing[1])}")
        tier = tier_of(cand.model, strong)
        if free.get(tier, 1) <= 0:
            why.append(f"no free {tier}-model slot")
        if not why and len(chosen) >= size:
            waiting += 1
            continue
        if why:
            held.append(f"{node.id}: {'; '.join(why)}")
            continue
        freed = (
            released_waits(snap).get(node.id)
            if cand.action in (Action.IMPLEMENT, Action.FIX)
            else None
        )
        chosen.append(
            {
                **({"released": release_text(freed)} if freed is not None else {}),
                "id": node.id,
                "kind": node.kind,
                "action": cand.action,
                "model": cand.model,
                "repos": cand.repos,
                "requires": node.requires,
                "migration": migration,
                "job": cand.job,
            }
        )
        starting.append(node.id)
        for locked in files:
            taken.setdefault((domain, locked), node.id)
        if tier in free:
            free[tier] -= 1
    return Selection(chosen=chosen, held=held, waiting_for_slot=waiting)
