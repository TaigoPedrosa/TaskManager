"""The build step: the merge the gate and the push act on."""

from taskmanager.core.models import Job
from taskmanager.core.status import ConditionStage, JobState
from taskmanager.engine import git as gitops
from taskmanager.engine.merge.jobs import CHECKS, MERGE
from taskmanager.engine.merge.push import PushStep


class BuildStep(PushStep):
    def _build(self, job: Job) -> str | JobState:
        # A resume rebuilds against a branch and target that may have moved since the answer was set.
        job.result.pop("already_landed", None)
        repo_dir, branch = self._dir(job), self.claims.branch_of(job.node_id)
        if self._at_top(job):
            top = self.claims.fetched_top(job.node_id, job.repo)
            target, creating = self.claims.ops.top_ref(job.repo, top), top != job.target
        else:
            target, creating = self.claims.target_ref(job.node_id, job.repo), False
        exists = bool(gitops.rev_parse(repo_dir, f"refs/heads/{branch}"))
        squash = None
        if not exists and not self.claims.is_container(self.claims.node(job.node_id)):
            # A task always has a branch by now; landing nothing would complete it untested.
            return self._needs_agent(
                job, "no branch", detail=f"{branch} does not exist in {job.repo}"
            )
        if (
            exists
            and not creating
            and not self.claims.is_container(self.claims.node(job.node_id))
            and gitops.is_ancestor(repo_dir, branch, target)
            and not gitops.has_commit_titled(repo_dir, target, *self._merged_titles(job))
        ):
            # Cut from the target and never committed to: nothing of the node was landed, and
            # running its rows on the target would blame the target for the missing work.
            return self._own_defect(
                job, f"{branch} carries no commit of its own: nothing was landed"
            )
        # A target not created yet is merged from its default branch and created by the push,
        # even when the branch adds nothing to it.
        if not exists or (
            not creating
            and (
                gitops.is_ancestor(repo_dir, branch, target)
                or gitops.diff_quiet(repo_dir, target, branch)
                or (squash := self._squashed(job, branch, target)) is not None
                or (
                    self.claims.is_container(self.claims.node(job.node_id))
                    and gitops.holds_nothing_past(repo_dir, target, branch)
                )
            )
        ):
            # A landing killed after its push, a repository with nothing to land, and a partial
            # container landing retried all resume here.
            job.result["already_landed"] = True
            if squash is not None:
                job.result["squash"] = squash
            return MERGE
        unmet = self.claims.conditions.unmet(job.node_id, ConditionStage.MERGE)
        self._drop_cleared_waits(job.node_id, unmet)
        if unmet:
            return self._blocked(job, "landing waits on " + "; ".join(c.needs for c in unmet))
        base = gitops.rev_parse(repo_dir, target)
        worktree = self._worktree_path(job)
        self._cut(job, repo_dir, worktree, base, self.claims.sparse_dirs(job.node_id, job.repo))
        job.worktree = str(worktree)
        job.result["base_sha"] = base
        # An earlier build's merge is not in this worktree: putting HEAD back on it would squash
        # that build's tree and leave this one's staged.
        job.result.pop("merged", None)
        since = self._squash_tip(job, self.jobs.for_node(job.node_id), branch, target)
        if not self._merge(job, worktree, branch, self._subject(job), since):
            return self._conflict(job)
        return CHECKS
