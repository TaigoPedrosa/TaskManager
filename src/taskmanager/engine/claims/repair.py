"""Reopening, resetting, deferring and abandoning a node."""

import re
from collections.abc import Callable
from typing import Any

from taskmanager.core import lifecycle
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Cycle, LifecycleError
from taskmanager.core.models import Node
from taskmanager.core.status import EXITS, IN_STEP, DecisionStatus, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims.core import LIVE_JOBS, _nothing, _UnmovedBranches
from taskmanager.engine.claims.verify import ClaimsVerify
from taskmanager.engine.claims.worktrees import ClaimsWorktrees
from taskmanager.engine.decisions import strand, withdraw_moot_stranded
from taskmanager.engine.gates import clear_red_targets
from taskmanager.engine.operations import OperationError
from taskmanager.engine.snapshot import apply_cycle, roll_up_ancestors, stored_status
from taskmanager.engine.validation import validate


class ClaimsRepair(ClaimsWorktrees, ClaimsVerify):
    def _idle(self, node_id: str) -> None:
        lease = self.runtime.get_lease(node_id)
        if lease is not None and self.live(lease):
            raise OperationError(
                f"{node_id} is mid-step, held by {lease.agent_id}: wait for the step to end, "
                "or release it",
                409,
            )
        job = next((j for j in self.jobs.for_node(node_id) if j.state in LIVE_JOBS), None)
        if job is not None:
            raise OperationError(f"{node_id} has job {job.id} {job.state}: wait for it", 409)

    def reopen(self, node_id: str, note: str, new_branch: bool = False) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        # Committed whether or not the reopen goes on: a decision about a node that is back
        # no longer holds anything.
        with self.nodes.transaction():
            withdraw_moot_stranded(self.ops)
        # A decision holding only the landing leaves the work a reopen sends it back to.
        landing = set(self.nodes.landing_dependencies(node_id))
        open_decisions = [
            d
            for d in self.nodes.get_dependencies(node_id)
            if d not in landing
            and (dep := self.nodes.get_node(d)) is not None
            and stored_status(dep) == DecisionStatus.OPEN
        ]
        if open_decisions:
            raise OperationError(
                f"an open decision blocks {node_id} ({', '.join(open_decisions)}): answer it first",
                409,
            )
        counted = [s for s in self._child_statuses(node_id) if s not in EXITS]
        all_done = bool(counted) and all(s == Status.DONE for s in counted)
        try:
            nxt = lifecycle.reopen(self.snapshots.cycle(node), all_done, new_branch)
        except LifecycleError as exc:
            raise OperationError(str(exc), 409) from exc
        retired: list[str] = []
        lines: list[str] = []
        undo: Callable[[], None] = _nothing
        if new_branch:
            retired, undo = self._retire_branch(node_id)
        elif stored_status(node) == Status.DONE:
            # A completed container's branch is on its target already; its new children are cut
            # from it with the target's head merged in.
            lines, undo = self._continue_branch(node_id)
        try:
            status = self._rewrite(node, nxt, ("reopen", note), "task reopen", clear_verdict=True)
        except BaseException:
            # A refused write leaves the node as it was, so its branches and worktrees stay too.
            undo()
            raise
        if self.is_container(node):
            self._note_retired(node_id, *retired)
        if lines:
            self.note(node_id, "merge", "\n".join(lines))
        return status

    def update_on_new_branch(self, node_id: str, **changes: Any) -> dict[str, Any]:
        """Applies `ops.update_node(**changes)` and, in the same write, sets aside the branch of
        every node under `node_id` that was cut from the target the change moves it off, so the
        next claim cuts it from the new one. Refused while `node_id` is in a step."""
        node = self.node(node_id)
        self._idle(node_id)
        if stored_status(node) in IN_STEP:
            raise OperationError(f"{node_id} is in a step: wait for it to end, or release it", 409)
        retired: dict[str, list[str]] = {}

        def recut(stale: list[str]) -> Callable[[], None]:
            undos: list[Callable[[], None]] = []

            def undo_all() -> None:
                for undo in undos:
                    undo()

            try:
                for stale_id in stale:
                    names, undo = self._retire_branch(stale_id)
                    undos.append(undo)
                    retired[stale_id] = names
            except BaseException:
                undo_all()
                raise
            return undo_all

        changed = self.ops.update_node(node_id, recut=recut, **changes)
        for stale_id, names in retired.items():
            self._note_retired(stale_id, *names)
        return changed

    def reset(self, node_id: str, to: Status, note: str, outcome: Outcome | None = None) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        if to == Status.DONE:
            self._prove_landed(node_id)
        # A reset says where the node is, and only DONE, proven above, says its code is on its
        # target: a reset to REVIEWED or FIXED leaves it off.
        unlanded = node.model_copy(update={"on_target": False})
        try:
            nxt = lifecycle.reset(self.snapshots.cycle(unlanded), to, outcome)
        except LifecycleError as exc:
            raise OperationError(str(exc), 400) from exc
        return self._rewrite(unlanded, nxt, ("reset", note), "task reset")

    def defer(self, node_id: str, note: str) -> Status:
        return self._set_aside(node_id, note, lifecycle.defer, "deferral", "task defer")

    def abandon(self, node_id: str, note: str) -> Status:
        return self._set_aside(node_id, note, lifecycle.abandon, "abandonment", "task abandon")

    def _set_aside(
        self,
        node_id: str,
        note: str,
        rule: Callable[[Cycle], Cycle],
        key: str,
        command: str,
    ) -> Status:
        node = self.node(node_id)
        self._idle(node_id)
        try:
            nxt = rule(self.snapshots.cycle(node))
        except LifecycleError as exc:
            raise OperationError(str(exc), 409) from exc
        return self._rewrite(node, nxt, (key, note), command)

    def _rewrite(
        self,
        node: Node,
        nxt: Cycle,
        note: tuple[str, str],
        command: str,
        *,
        clear_verdict: bool = False,
    ) -> Status:
        after = apply_cycle(node, nxt)
        if clear_verdict:
            after = after.model_copy(update={"verdict": None})
        with self.nodes.transaction():
            # Read inside the transaction, so a claim landing just before it is seen.
            before = self.snapshots.build()
            self.nodes.save_node(after)
            self._refuse(validate(before, self.snapshots.build(), {node.id}, _UnmovedBranches()))
            clear_red_targets(self.nodes, node.id)
            self.note(node.id, *note)
            if nxt.status in (Status.DEFERRED, Status.ABANDONED):
                self._strand(node.id, nxt.status)
            roll_up_ancestors(self.ops, node.id)
            withdraw_moot_stranded(self.ops)
        self._ledger(command, node.id, {"from": node.status, "to": nxt.status})
        return nxt.status

    def _prove_landed(self, node_id: str) -> None:
        """Each repository is proven by the commit a squashed landing recorded there, else by
        the node's branch being on its target; either way its checks run on that target."""
        branch = self.branch_of(node_id)
        at_top = self.ops.landing_parent(node_id) is None
        node = self.node(node_id)
        container = self.is_container(node)
        squashes = self.recorded_squashes(node_id) if container and node.on_target else {}
        repos = self.repos_of(node_id)
        if not container and not repos:
            raise OperationError(
                f"{node_id} has no target_repo: nothing proves it landed; set --repo first", 409
            )
        for repo in repos:
            repo_dir = self.root / repo
            target, ref = self.target_of(node_id, repo), self.target_ref(node_id, repo)
            if at_top:
                self._fetch(repo, self.ops.remote(repo), target, fresh=True)
            held = gitops.rev_parse(repo_dir, f"refs/heads/{branch}")
            squash = squashes.get(repo)
            if squash is not None and not gitops.is_ancestor(repo_dir, squash, ref):
                raise OperationError(f"{squash[:12]} is not on {target} in {repo}: land it", 409)
            if squash is not None and not gitops.is_ancestor(repo_dir, squash, branch):
                # A squash the branch does not carry: what the branch holds past it is read as
                # what merging the branch into the squash would change.
                if held and not gitops.holds_nothing_past(repo_dir, squash, branch):
                    raise OperationError(
                        f"{branch} holds commits that {squash[:12]} did not take in {repo}: "
                        "land it",
                        409,
                    )
            elif held:
                # A continued branch carries its squash and the target's later commits, so it is
                # on its target when merging it there changes nothing.
                on = gitops.is_ancestor(repo_dir, branch, ref) or (
                    container and gitops.holds_nothing_past(repo_dir, ref, branch)
                )
                if not on:
                    raise OperationError(
                        f"{branch} is not on {target} in {repo}: land it first", 409
                    )
            elif not container:
                raise OperationError(f"{branch} does not exist in {repo}", 409)
            # Each repository's checks read the target that repository's code landed on.
            verified = self.verify(node_id, ref, repo)
            if not verified.passed:
                raise OperationError(
                    f"verifications red on {target} in {repo} (full output: tm verify run "
                    f"{node_id} --ref {ref}):\n{verified.report}",
                    409,
                )

    def _retire_branch(self, node_id: str) -> tuple[list[str], Callable[[], None]]:
        """Keeps the old branch as `<branch>@<n>`, and its worktree beside the old path under the
        same suffix, so the reopened node is cut clean where its worktree always goes. Every
        cloned repository is swept: a set-aside child that later comes back would otherwise build
        on the old branch in a repository only it touched. The names it moved to, and a function
        that puts every repository back as it was."""
        branch = self.branch_of(node_id)
        undos: list[Callable[[], None]] = []

        def undo_all() -> None:
            for undo in undos:
                undo()

        retired: list[str] = []
        try:
            for repo in self.known_repos():
                name, undo = self._retire(repo, branch)
                undos.append(undo)
                if name:
                    retired.append(name)
        except BaseException:
            undo_all()
            raise
        return retired, undo_all

    def _continue_branch(self, node_id: str) -> tuple[list[str], Callable[[], None]]:
        """Continues a completed container's branch in every cloned repository that holds it, its
        base's head merged in; a branch holding commits its base lacks, such as a landed child's
        that was later deferred, is set aside instead, since merging the base cannot make it
        landed. The `:merge` lines of both, and a function that puts every repository back as it
        was and raises nothing."""
        branch = self.branch_of(node_id)
        squashes = self.recorded_squashes(node_id)
        lines: list[str] = []
        undos: list[Callable[[], None]] = []

        def undo_all() -> None:
            for undo in undos:
                undo()

        try:
            for repo in self.known_repos():
                repo_dir = self.root / repo
                # Resolving the base fetches or creates branches, so a repository without the
                # branch is left untouched.
                if not gitops.rev_parse(repo_dir, f"refs/heads/{branch}"):
                    continue
                base = self._base_ref(node_id, repo)
                if self._spent(repo_dir, branch, base, squashes.get(repo)):
                    moved, undo = self._continuation(node_id, repo, branch, base)
                    lines += moved
                else:
                    name, undo = self._retire(repo, branch)
                    lines.append(f"{repo}: {branch} held commits {base} lacks, set aside as {name}")
                undos.append(undo)
        except BaseException:
            undo_all()
            raise
        return lines, undo_all

    def _note_retired(self, node_id: str, *names: str) -> None:
        """Records where a node's branch went when `tm task reopen --new-branch` or `tm task
        update --new-branch` sets it aside, the only writers of a `retired:` line: a container's
        first one is the `backup` of its first landing, since a fix continues its own branch."""
        found = self.nodes.get_section(node_id, "merge")
        text = found.content if found else ""
        if names and not re.search(r"^retired: ", text, re.MULTILINE):
            kept = "granular history kept" if self.is_container(self.node(node_id)) else "set aside"
            self.note(node_id, "merge", f"{kept}\nretired: {names[0]}")

    def _strand(self, node_id: str, status: Status) -> None:
        strand(self.ops, node_id, status)

    def _child_statuses(self, node_id: str) -> list[Status]:
        return [
            Status(kid.status)
            for kid_id in self.nodes.get_children(node_id)
            if (kid := self.nodes.get_node(kid_id)) is not None and kid.kind != NodeKind.DECISION
        ]
