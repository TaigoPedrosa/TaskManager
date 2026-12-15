"""The success that ends a landing job."""

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState
from taskmanager.engine import git as gitops
from taskmanager.engine.landing.stops import Stops


class VerifyStep(Stops):
    def _verify(self, job: Job) -> JobState:
        """The landing's end: its verifications ran on the merge tree before the target moved.
        A landing with no merge tree whose code never went through a landing of this node (its
        branch adds nothing to the target) runs them on the target, since no step ever did, and
        a red row is the node's own defect. A landing killed after its push already ran them."""
        if "own_verify" not in job.result and not self._landed_before(job):
            verified = self._verified(job, self._target_ref(job))
            job.result["own_verify"] = verified.report
            self._keep_verify(
                job, gitops.rev_parse(self._dir(job), self._target_ref(job)), verified
            )
            if not verified.passed and not self._advisory(job.node_id):
                return self._own_defect(
                    job,
                    f"own verifications red on the target (full output: {self._log(job)}, run "
                    f"verify):\n{verified.report}",
                )
        self._remove_worktree(job)
        return self._succeed(job, str(job.result.get("own_verify", "nothing left to land")))

    def _landed_before(self, job: Job) -> bool:
        branch = self.claims.branch_of(job.node_id)
        return bool(job.result.get("squash")) or gitops.has_commit_titled(
            self._dir(job), self._target_ref(job), f"merge({job.node_id}): land {branch} on "
        )

    def _container_lines(self, job: Job) -> str:
        """The `:merge` lines a container's landing records: the `backup:` branch when a child
        landed on it, and the `squash:` commit once it is on the target, which export, restore
        and the reviews read back. A squash already recorded is not written twice."""
        lines = ""
        node_id = job.node_id
        if any(
            self.claims.ops.landing_parent(child) == node_id
            for child in self.claims.nodes.get_children(node_id)
        ):
            lines += f"\nbackup: {self.claims.branch_of(node_id)}"
        squash = str(job.result.get("squash") or "")
        if (
            squash
            and gitops.is_ancestor(self._dir(job), squash, self._target_ref(job))
            and self.claims.recorded_squashes(node_id).get(job.repo) != squash
        ):
            lines += f"\nsquash: {job.repo} {squash}"
        return lines

    def _succeed(self, job: Job, report: str) -> JobState:
        summary = "\n".join(
            [f"{job.repo}: landed on {job.target}", *job.result.get("gate_times", []), report]
        )
        if self.claims.is_container(self.claims.node(job.node_id)):
            summary += self._container_lines(job)
        if job.result.get("fold_backup"):
            summary += (
                f"\nfolded into one commit, the previous head kept at {job.result['fold_backup']}"
            )
        repos = self.claims.repos_of(job.node_id)
        later = repos[repos.index(job.repo) + 1 :] if job.repo in repos else []
        # Read before the transaction: reading the target may fetch it.
        landed_at = "" if later else gitops.rev_parse(self._dir(job), self._target_ref(job))
        # The job's SUCCEEDED and the node's result commit together: a reader polling the job
        # never sees it succeeded on a node that has not moved, and a crash leaves neither.
        with self.claims.nodes.transaction():
            if not self._end(job, JobState.SUCCEEDED, verify=report):
                return self._state(job)
            if not later:
                self.claims.landed(job.node_id, summary, landed_at)
                return JobState.SUCCEEDED
            # One landing job per repository, in order, under the same lease; a pushed target
            # is never rolled back, so a later repository's failure leaves this one landed.
            following = self._new_job(
                JobKind.LAND,
                job.node_id,
                later[0],
                self.claims.target_of(job.node_id, later[0]),
                {},
            )
            job.result["next"] = following.id
            self.jobs.set_state(job, {JobState.SUCCEEDED})
            self.claims.note(job.node_id, "merge", summary)
        # The next repository runs as its own job, so whatever stops it is ended against it,
        # not against this one, which has already succeeded.
        if not self.detach:
            return self.run(following.id)
        self._spawn(following)
        return JobState.SUCCEEDED
