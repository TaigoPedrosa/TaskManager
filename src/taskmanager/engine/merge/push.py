"""The push step: squash, publish under the push lock, move the branch, after_merge."""

import fcntl
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import IO, Any, Literal
from urllib.parse import quote

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.strip import LIMIT_CAP
from taskmanager.engine import gates
from taskmanager.engine import git as gitops
from taskmanager.engine.gates import GateRun
from taskmanager.engine.git import GitManager
from taskmanager.engine.merge import generated
from taskmanager.engine.merge.gate import GREEN_TIP
from taskmanager.engine.merge.jobs import CHECKS, MERGE, PUSHED
from taskmanager.engine.merge.stops import Stops

PUSH_TRIES = 3
PUSH_LOCK_WAIT_SECONDS = 300
PUSH_LOCK_POLL_SECONDS = 0.2
PUSH_PAUSE_SECONDS = 5
# ponytail: one fixed limit for every after_merge hook; a repos.<repo> key if a hook needs longer.
AFTER_MERGE_TIMEOUT_SECONDS = 600
PUSH_ERROR_LINES = 5
# What git says of a push that lost because the branch was somewhere else by then.
_MOVED_BRANCH = re.compile(r"fetch first|non-fast-forward|stale info")


def _git_failure(run: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return {
        "command": shlex.join(run.args),
        "exit_code": run.returncode,
        "stderr": "\n".join(run.stderr.splitlines()[:PUSH_ERROR_LINES]),
    }


class PushStep(Stops):
    def _push(self, job: Job) -> str | JobState:
        worktree = Path(self._require_worktree(job))
        if not self._at_top(job):
            return self._move_branch(job, worktree, PUSHED, MERGE, CHECKS)
        repo_dir, remote = self._dir(job), self.claims.ops.remote(job.repo)
        moved = gitops.tracking(remote, job.target)
        while (tries := int(job.result.get("push_tries", 0))) < PUSH_TRIES:
            if tries:
                # A remote that did not answer usually does a few seconds later; trying again at
                # once spends every try on the same blip.
                self.sleep(PUSH_PAUSE_SECONDS * tries)
            head, run = gitops.ls_remote(repo_dir, remote, f"refs/heads/{job.target}")
            if head and head != job.result["base_sha"]:
                # The full gate runs at the tip that is pushed, so a moved target is merged in
                # and gated again.
                gitops.fetch(repo_dir, remote, job.target)
                subject = f"merge({job.node_id}): {moved} into its landing"
                # Recorded before the merge: a conflict parks the job here, and the resumed gate
                # attributes a red tip against the target it now contains.
                job.result["base_sha"] = gitops.rev_parse(repo_dir, moved)
                self._unsquash(job, worktree)
                if not self._merge(job, worktree, moved, subject, side="theirs"):
                    return self._conflict(job)
                return CHECKS
            # A remote that answered with no such branch is one this push creates.
            if head or run.returncode == 0:
                if not self._running(job):
                    return self._state(job)
                fold = self._fold_base(job)
                if (stopped := self._squash(job, worktree, fold)) is not None:
                    return stopped
                lease = self._keep_backup(job) if fold else None
                run = self._publish(job, worktree, remote, lease)
                if run.returncode == 0:
                    self._store_green_tip(job, worktree)
                    self._after_merge(job, worktree)
                    return PUSHED
            job.result["push_tries"] = tries + 1
            job.result.setdefault("push_errors", []).append(_git_failure(run))
        return self._push_gave_up(job, MERGE)

    def _push_gave_up(self, job: Job, again: str) -> str | JobState:
        """Tries lost to a branch that moved are siblings landing, which a second round of tries
        may outlast; one round only, since siblings landing in a row would lose it again, and any
        try git failed for another reason is the owner's."""
        errors = job.result.get("push_errors", [])
        if job.result.get("push_retried") or not all(
            _MOVED_BRANCH.search(e["stderr"]) for e in errors
        ):
            return self._needs_agent(
                job, "push_failed", detail=f"{PUSH_TRIES} tries to move {job.target} failed"
            )
        job.result["push_retried"] = True
        job.result["push_tries"] = 0
        return again

    def _store_green_tip(self, job: Job, worktree: Path) -> None:
        """The gate's green run of the tip is the baseline of the commit the push moved the target
        to, so the next landing on it, and a spec's first claim, need no run of their own."""
        green = job.result.pop(GREEN_TIP, None)
        if green is None:
            return
        gate = self._gate_config(job.repo, "main")
        assert gate is not None, "a green main run was stored for a repository with a main gate"
        key = gates.baseline_key(gate, gitops.cone_of(worktree))
        run = GateRun(0, frozenset(), "", tests_ran=green["tests_ran"])
        self.cache.put_baseline(job.repo, gitops.rev_parse(worktree, "HEAD"), key, run)

    def _merge(
        self,
        job: Job,
        worktree: Path,
        ref: str,
        subject: str,
        base: str | None = None,
        side: Literal["ours", "theirs"] = "ours",
    ) -> bool:
        """Merges `ref` into the worktree; a conflict made only of the repository's `generated`
        files is rebuilt in place, any other one is left for an agent."""
        merged = (
            gitops.merge_no_ff(worktree, ref, subject)
            if base is None
            else gitops.merge_no_ff(worktree, ref, subject, base)
        )
        if merged:
            return True
        repo = self.config.repos.get(job.repo)
        if repo is None or not repo.generated:
            return False
        gate = self._gate_config(job.repo, "main") or self._gate_config(job.repo, "parent")
        return generated.rebuild(
            worktree,
            repo.generated,
            side,
            gate.timeout if gate else LIMIT_CAP,
            self.config.wrapper(),
            self._log(job),
        )

    def _publish(
        self, job: Job, worktree: Path, remote: str | None, lease: str | None
    ) -> subprocess.CompletedProcess[str]:
        """A push to a remote as it is. The repository's own push moves a checked-out target's
        index and files before the ref compare-and-swap, so two of them at once leave a push that
        lost with the winner's tree half-applied: they run one at a time per target, and a loser
        puts the checkout back."""
        if remote is not None:
            return self._timed_push(job, worktree, remote, lease)
        lock = (
            self.root
            / ".taskmanager"
            / "locks"
            / f"push-{quote(job.repo, safe='')}-{quote(job.target, safe='')}"
        )
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as held:
            with self._part(job, "lock_wait", lock="push") as part:
                part.ok = self._acquire(held)
            if not part.ok:
                return subprocess.CompletedProcess(
                    ["git", "push", job.target],
                    1,
                    "",
                    f"timed out after {PUSH_LOCK_WAIT_SECONDS}s waiting for another push into "
                    f"{job.target}",
                )
            run = self._timed_push(job, worktree, None, lease)
            if run.returncode != 0:
                self._restore_checkout(job, worktree)
            return run

    def _timed_push(
        self, job: Job, worktree: Path, remote: str | None, lease: str | None
    ) -> subprocess.CompletedProcess[str]:
        with self._part(job, "push") as part:
            run = gitops.push(worktree, remote, job.target, lease)
            part.ok = run.returncode == 0
        return run

    @staticmethod
    def _acquire(held: IO[str]) -> bool:
        # A push runs the repository's receive-pack hooks; one that hangs must not stall every
        # later landing into the target, so a waiter gives up and the push counts as a failed try.
        deadline = time.monotonic() + PUSH_LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return False
                time.sleep(PUSH_LOCK_POLL_SECONDS)

    def _restore_checkout(self, job: Job, worktree: Path) -> None:
        try:
            checkout = GitManager(self._dir(job)).find_worktree(job.target)
        except subprocess.CalledProcessError:
            # The push's own failure is what the landing reports; a checkout that cannot be
            # listed is left as it is.
            return
        if checkout is None:
            return
        state = gitops.restore_if_half_applied(checkout, gitops.tree_of(worktree, "HEAD"))
        if state == "left":
            self.claims.note(
                job.node_id,
                "merge",
                f"{job.repo}: the push to {job.target} was refused and its checkout holds "
                "changes of its own, left as they are",
            )

    def _after_merge(self, job: Job, worktree: Path) -> None:
        """The repository's `after_merge` hook, for a container's push only: the push already
        happened, so a red hook is recorded and the landing goes on."""
        repo_config = self.config.repos.get(job.repo)
        hook = repo_config.after_merge if repo_config is not None else None
        if hook is None or not self.claims.is_container(self.claims.node(job.node_id)):
            return
        command = gates.render(
            hook,
            target=job.target,
            branch=self.claims.branch_of(job.node_id),
            node=job.node_id,
            repo=job.repo,
        )
        with self._part(job, "after_merge") as part:
            run = gates.run_gate(
                command, worktree, AFTER_MERGE_TIMEOUT_SECONDS, None, wrapper=self.config.wrapper()
            )
            part.ok, part.timed_out = run.exit_code == 0, run.timed_out
        self.claims.note(
            job.node_id,
            "merge",
            f"{job.repo}: after_merge `{command}` exited {run.exit_code}\n{run.tail}".rstrip(),
        )

    def _move_branch(
        self, job: Job, worktree: Path, done: str, again: str, regate: str
    ) -> str | JobState:
        """Moves a local container branch to the worktree's HEAD by compare-and-swap, under the
        branch's lock alone; a branch that moved meanwhile is merged in and gated again. The move is
        the repository's own push, so a checkout of the branch moves with its files, and one
        with uncommitted changes refuses it rather than being left with the move staged."""
        tries = int(job.result.get("push_tries", 0))
        if tries >= PUSH_TRIES:
            return self._push_gave_up(job, again)
        with self._part(job, "lock_wait", lock="branch") as part:
            part.ok = self._lock(job)
        if not part.ok:
            return self._park_branch_lock(job)
        ref = f"refs/heads/{job.target}"
        repo_dir = self._dir(job)
        try:
            if not self._running(job):
                return self._state(job)
            if (stopped := self._squash(job, worktree)) is not None:
                return stopped
            base = str(job.result["base_sha"])
            # Every mover of this branch is serialised by the branch lock held here, so the push
            # lock would only add a wait that outlasts a waiter's branch-lock patience.
            run = self._timed_push(job, worktree, None, f"{ref}:{base}")
            if run.returncode == 0:
                return done
            self._restore_checkout(job, worktree)
            moved = gitops.rev_parse(repo_dir, ref)
        finally:
            self._release_branch(job.repo, job.target, job.id)
        job.result["push_tries"] = tries + 1
        if moved == base:
            job.result.setdefault("push_errors", []).append(_git_failure(run))
            return again
        job.result["base_sha"] = moved
        self._unsquash(job, worktree)
        subject = f"merge({job.node_id}): {job.target} moved"
        if not self._merge(job, worktree, moved, subject, side="theirs"):
            return self._conflict(job)
        return regate

    def _fold_base(self, job: Job) -> str | None:
        """The first landing's base when this spec landing may replace the commits its earlier
        landings put on the target, so the target keeps one commit of the spec; None otherwise,
        with the reason in the `:merge` note."""
        if job.kind != JobKind.MERGE or self.claims.node(job.node_id).kind != NodeKind.SPEC:
            return None
        earlier = self.jobs.succeeded_land_jobs(job.node_id, job.repo)
        if not earlier:
            return None
        base, why = self._fold_refusal(job, earlier)
        if why is None:
            return base
        kept = self._drop_fold_backup(job)
        if job.result.get("fold_skipped") != why:
            job.result["fold_skipped"] = why
            tail = f"; {kept} holds the previous head" if kept else ""
            self.claims.note(job.node_id, "merge", f"{job.repo}: fold skipped, {why}{tail}")
        return None

    def _drop_fold_backup(self, job: Job) -> str | None:
        """Deletes the backup branch of a fold that did not go ahead, while it still points at
        the head it was cut at; the name of one that stays, else None."""
        name = str(job.result.pop("fold_backup", None) or "")
        at = str(job.result.pop("fold_backup_at", None) or "")
        if not name or (at and gitops.delete_branch(self._dir(job), name, at)):
            return None
        return name

    def _fold_refusal(self, job: Job, earlier: list[Job]) -> tuple[str, str | None]:
        """The first landing's base, and why the range above it cannot be rewritten (None when
        it can). Rewriting is safe only while nobody else can hold a commit of the range: the
        owner's branches and the fetch remote are both read."""
        repo_dir, target = self._dir(job), job.target
        base = str(earlier[0].result.get("base_sha") or "")
        if self.claims.ops.remote(job.repo) is not None:
            return base, "push is on, so the target is shared"
        span = gitops.rev_list(repo_dir, f"{base}..{target}") if base else []
        squashes = {str(j.result["squash"]) for j in earlier if j.result.get("squash")}
        if not span or not gitops.is_ancestor(repo_dir, base, target):
            return base, f"{target} no longer sits on the first landing's base"
        if not set(span) <= squashes:
            return base, f"commits that are not this spec's sit on {target}"
        remote = self.config.fetch_remote(job.repo)
        if remote:
            pushed, run = gitops.ls_remote(repo_dir, remote, f"refs/heads/{target}")
            if run.returncode != 0:
                return base, f"{remote} could not be read"
            if pushed and not (
                gitops.fetch(repo_dir, remote, target) and gitops.rev_parse(repo_dir, pushed)
            ):
                return base, f"{remote}/{target} could not be fetched"
            if pushed and any(gitops.is_ancestor(repo_dir, sha, pushed) for sha in span):
                return base, f"{remote}/{target} holds the range"
        own = self.claims.branch_of(job.node_id)
        for sha in span:
            for branch in gitops.contains(repo_dir, sha):
                if branch not in (target, own) and not branch.startswith((f"{own}@", "backup/")):
                    return base, f"branch {branch} holds {sha[:12]}"
        return base, None

    def _keep_backup(self, job: Job) -> str:
        """Sets the target's head aside as `backup/<node>` (`-r<n>` when taken) before the fold
        replaces it, and returns the lease that makes the replacing push fail if it moved."""
        head, repo_dir = str(job.result["base_sha"]), self._dir(job)
        name = str(job.result.get("fold_backup") or "")
        if not name or gitops.rev_parse(repo_dir, f"refs/heads/{name}") != head:
            name, n = f"backup/{job.node_id}", 1
            while not gitops.ensure_branch(repo_dir, name, head):
                n += 1
                name = f"backup/{job.node_id}-r{n}"
            job.result["fold_backup"], job.result["fold_backup_at"] = name, head
            self.jobs.update(job)
        return f"refs/heads/{job.target}:{head}"

    def _squash(self, job: Job, worktree: Path, parent: str | None = None) -> JobState | None:
        """Replaces a container's gated merge at HEAD by one commit that holds its tree on the
        target's head, so the target gains one commit and the container's branch keeps the
        granular history. None when the worktree is ready to move the target."""
        if job.kind != JobKind.MERGE or not self.claims.is_container(self.claims.node(job.node_id)):
            return None
        self._unsquash(job, worktree)
        repo_dir = self._dir(job)
        merged, tree = gitops.rev_parse(worktree, "HEAD"), gitops.tree_of(worktree, "HEAD")
        sha = gitops.commit_tree(
            repo_dir,
            tree,
            parent or str(job.result["base_sha"]),
            self.claims.squash_subject(job.node_id, job.repo),
        )
        gitops.reset_soft(worktree, sha)
        if gitops.tree_of(worktree, "HEAD") != tree:
            return self._needs_agent(job, "error")
        job.result.update(
            squash=sha,
            merged=merged,
            tip=gitops.rev_parse(repo_dir, self.claims.branch_of(job.node_id)),
        )
        # Written before the target moves: a landing killed after its move is recognised by it.
        return None if self.jobs.update(job) else self._state(job)

    @staticmethod
    def _unsquash(job: Job, worktree: Path) -> None:
        """Puts HEAD back on the gated merge, which a merge of a moved target and a resolved
        conflict both build on; the trees are equal, so the index stays as it is."""
        if (merged := job.result.pop("merged", None)) is not None:
            gitops.reset_soft(worktree, str(merged))

    def _squash_tip(self, job: Job, jobs: list[Job], carries: str, landed_on: str) -> str | None:
        """The branch tip the latest landing squash on `landed_on` was cut from, while `carries`
        still holds it: the merge base that leaves only the range after the squash to conflict,
        where the history's own base is the ancestor before the whole squashed range. A squash
        `carries` already holds is passed over: a continued branch took the target in, so git's
        own merge base is at or after it and the old tip would conflict on lines the target
        changed since."""
        repo_dir = self._dir(job)
        return next(
            (
                str(j.result["tip"])
                for j in reversed(jobs)
                if j.kind == JobKind.MERGE
                and j.state == JobState.SUCCEEDED
                and j.repo == job.repo
                and j.result.get("squash")
                and j.result.get("tip")
                and gitops.is_ancestor(repo_dir, str(j.result["squash"]), landed_on)
                and gitops.is_ancestor(repo_dir, str(j.result["tip"]), carries)
                and not gitops.is_ancestor(repo_dir, str(j.result["squash"]), carries)
            ),
            None,
        )

    def _squashed(self, job: Job, branch: str, target: str) -> str | None:
        """A container's branch is never an ancestor of its target once squashed: an earlier
        landing job of this branch's current tip that put its squash on the target proves it,
        and the squash is returned."""
        repo_dir = self._dir(job)
        tip = gitops.rev_parse(repo_dir, branch)
        return next(
            (
                str(j.result["squash"])
                for j in reversed(self.jobs.for_node(job.node_id))
                if j.kind == JobKind.MERGE
                and j.repo == job.repo
                and j.result.get("squash")
                and j.result.get("tip") == tip
                and gitops.is_ancestor(repo_dir, str(j.result["squash"]), target)
            ),
            None,
        )
