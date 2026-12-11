"""The syncs a claim waits on."""

from taskmanager.core import lifecycle
from taskmanager.core.models import Lease
from taskmanager.core.status import EXITS, Action, JobState, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.chains import TOP, landing_chain, meeting, satisfied, sync_pairs
from taskmanager.engine.claims.core import ClaimsCore, SyncPair
from taskmanager.engine.snapshot import lock_index
from taskmanager.engine.stepgraph import Snapshot

_UNLANDED = frozenset({Status.READY}) | EXITS


class ClaimsSync(ClaimsCore):
    def _sync_pairs(self, node_id: str, snap: Snapshot) -> list[SyncPair]:
        """(source, base, carrier) per merge a claim of `node_id` may need: the carrier is the
        node whose landing put the dependency's code on the source."""
        pairs: list[SyncPair] = []
        for dep in [*snap.inherited_edges(node_id), *self._file_peers(node_id, snap)]:
            if not isinstance(snap.status(dep), Status):
                continue
            carrier = meeting(snap, node_id, dep)
            for source, base in sync_pairs(snap, node_id, dep):
                if (source, base, carrier) not in pairs:
                    pairs.append((source, base, carrier))
        return pairs

    @staticmethod
    def _file_peers(node_id: str, snap: Snapshot) -> list[str]:
        """The started nodes declaring a file `node_id` locks whose landing has freed it from the
        file wait: their code is on a branch it builds on and must reach each base in between."""
        sets, index = lock_index(snap)
        own = {node_id, *snap.descendants(node_id)}
        peers = {nid for key in sets[node_id] for nid in index.get(key, ())} - own
        return sorted(
            peer
            for peer in peers
            if snap.status(peer) not in _UNLANDED
            and not any(snap.status(x) in EXITS for x in landing_chain(snap, peer))
            and satisfied(snap, node_id, peer)
        )

    def sync_units(self, pairs: list[SyncPair]) -> list[tuple[str, str, str]]:
        """(source ref, base branch, repository) for each pair and repository where the base
        lacks both the carrier's landed branch and the source. Only the dependency's code
        triggers a sync, never the source merely moving on; a repository without the carrier's
        branch has nothing to sync. A carrier landed with an empty diff is on the source's tree
        but not its history, so the base holding the source is what ends its sync. A carrier
        squashed onto the target is never an ancestor of it, so a base that already holds every
        change of the carrier's branch is up to date."""
        units: list[tuple[str, str, str]] = []
        fetched: set[tuple[str, str]] = set()
        for source, base, carrier in pairs:
            base_branch, carried = self.branch_of(base), self.branch_of(carrier)
            for repo in self.known_repos():
                repo_dir = self.root / repo
                # `base` lands on `source`, so the source is read where `base`'s landing reads it.
                source_ref = self.target_ref(base, repo)
                top = self.target_of(base, repo) if source.startswith(TOP) else None
                if top is not None and (repo, top) not in fetched:
                    gitops.fetch(repo_dir, self.ops.remote(repo), top)
                    fetched.add((repo, top))
                present = all(
                    gitops.rev_parse(repo_dir, ref)
                    for ref in (f"refs/heads/{base_branch}", f"refs/heads/{carried}", source_ref)
                )
                unit = (source_ref, base_branch, repo)
                if (
                    present
                    and not gitops.is_ancestor(repo_dir, carried, base_branch)
                    and not gitops.is_ancestor(repo_dir, source_ref, base_branch)
                    and not gitops.holds_nothing_past(repo_dir, base_branch, carried)
                    and unit not in units
                ):
                    units.append(unit)
        return units

    def own_sync_unit(self, node_id: str) -> tuple[str, str, str] | None:
        """(base ref, branch, repository) when a task's implement or fix would reuse a branch that
        lacks its base's head: the step builds on what landed while the task waited, never on
        the base it was cut from. A container's branch continues at its own cut instead, and a
        fix whose branch holds nothing past its base is cut afresh from the base."""
        node = self.node(node_id)
        if self.is_container(node):
            return None
        action = lifecycle.next_action(self.snapshots.cycle(node))
        repos = self.repos_of(node_id)
        if action not in (Action.IMPLEMENT, Action.FIX) or not repos:
            return None
        repo, branch = repos[0], self.branch_of(node_id)
        repo_dir = self.root / repo
        if not gitops.rev_parse(repo_dir, f"refs/heads/{branch}"):
            return None
        if self.ops.landing_parent(node_id) is None:
            gitops.fetch(repo_dir, self.ops.remote(repo), self.target_of(node_id, repo))
        base = self.target_ref(node_id, repo)
        if not gitops.rev_parse(repo_dir, base) or gitops.is_ancestor(repo_dir, base, branch):
            return None
        if action == Action.FIX and gitops.holds_nothing_past(repo_dir, base, branch):
            return None
        return (base, branch, repo)

    def hold_for_sync(self, node_id: str) -> bool:
        """tm's own lease on the node while its sync runs: the node stays at its status and
        unclaimed, and the sync's agent, if one is needed, takes this lease over.

        The claim expects the node's own status, so a racing claim that moved the node, or
        already holds it, makes this one write nothing."""
        node = self.node(node_id)
        lease = Lease(
            task_id=node_id,
            agent_id="tm",
            session_id="tm",
            branch_name=self.branch_of(node_id),
            ttl_seconds=self.ttl_for(Action.SYNC),
            action=Action.SYNC,
        )
        return self.runtime.claim(lease, [], node, expected=Status(node.status))

    def sync_done(self, node_id: str) -> None:
        self.node(node_id)
        self.runtime.release_lease(node_id)
        self._ledger("job sync", node_id, {"state": JobState.SUCCEEDED.value})
